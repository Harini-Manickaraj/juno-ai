"""Security, ACL, Origin/Host/CSRF, password auth, env scrubbing, and Docker sandbox tests."""

import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from agents.roles import create_sdlc_agents
from tests._helpers import IsolatedWorkspaceTestCase, _mock_fn_response, _mock_text_response
import tools
import web_server


class TestSecurityAndAccessControl(IsolatedWorkspaceTestCase):
    def test_role_least_privilege_permissions(self):
        agents = create_sdlc_agents()
        self.assertEqual(set(agents.keys()), {"analyst", "architect", "developer", "qa_debugger", "writer", "reviewer"})
        self.assertNotIn("run_command", agents["analyst"].allowed_tools)
        self.assertNotIn("run_command", agents["architect"].allowed_tools)
        self.assertNotIn("run_command", agents["developer"].allowed_tools)
        self.assertNotIn("run_command", agents["writer"].allowed_tools)
        self.assertNotIn("run_command", agents["qa_debugger"].allowed_tools)
        self.assertNotIn("run_command", agents["reviewer"].allowed_tools)
        self.assertNotIn("edit_file", agents["reviewer"].allowed_tools)
        self.assertEqual(agents["reviewer"].allowed_tools, ["list_files", "read_file", "grep_search", "write_file"])

    def test_workspace_sandbox_blocks_traversal_and_git_metadata(self):
        with self.assertRaises(ValueError):
            tools._safe_path("../.env")
        with self.assertRaises(ValueError):
            tools._safe_path(".git/config")
        safe = tools._safe_path(".factory/01_requirements.md")
        self.assertTrue(safe.is_relative_to(tools.WORKSPACE_DIR.resolve()))

    def test_gemini_api_key_stripped_from_run_command_env(self):
        """GEMINI_API_KEY must not be present in the env passed to subprocess."""
        captured_env = {}

        import subprocess as _sp


        def mock_run(*args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            # Return a fake successful result
            result = _sp.CompletedProcess(args=args, returncode=0, stdout="", stderr="")
            return result

        with patch("subprocess.run", side_effect=mock_run):
            with patch.dict("os.environ", {"GEMINI_API_KEY": "super-secret-key", "GOOGLE_API_KEY": "also-secret"}):
                tools.run_command("echo hello", auto_approve=True)

        self.assertNotIn("GEMINI_API_KEY", captured_env,
                         "GEMINI_API_KEY must be stripped from subprocess env")
        self.assertNotIn("GOOGLE_API_KEY", captured_env,
                         "GOOGLE_API_KEY must be stripped from subprocess env")

    def test_run_command_also_strips_star_key_secret_token_vars(self):
        """Strict allowlist must strip *_KEY, *_SECRET, *_TOKEN and non-allowlisted vars."""
        captured_env = {}

        import subprocess as _sp

        def mock_run(*args, **kwargs):
            captured_env.update(kwargs.get("env") or {})
            return _sp.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

        with patch("subprocess.run", side_effect=mock_run):
            with patch.dict("os.environ", {
                "MY_API_KEY": "v1",
                "DB_SECRET": "v2",
                "AUTH_TOKEN": "v3",
                "DATABASE_URL": "postgres://secret",
                "LANG": "C.UTF-8",
            }):
                tools.run_command("echo hello", auto_approve=True)

        self.assertNotIn("MY_API_KEY", captured_env)
        self.assertNotIn("DB_SECRET", captured_env)
        self.assertNotIn("AUTH_TOKEN", captured_env)
        self.assertNotIn("DATABASE_URL", captured_env)
        self.assertEqual(captured_env.get("LANG"), "C.UTF-8")

    def test_analyst_cannot_write_python_files(self):
        """Product Analyst role must be blocked from writing .py files."""
        tools.set_current_role("Product Analyst")
        try:
            with self.assertRaises(PermissionError) as ctx:
                tools.check_write_permission("Product Analyst", "hack.py")
            self.assertIn("[PERMISSION DENIED]", str(ctx.exception))
        finally:
            tools.set_current_role(None)

    def test_analyst_can_only_write_factory_01_prefix(self):
        """Product Analyst can write .factory/01_ files but nothing else."""
        # allowed
        tools.check_write_permission("Product Analyst", ".factory/01_requirements.md")
        # blocked
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Product Analyst", ".factory/02_architecture.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Product Analyst", "README.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Product Analyst", "main.py")

    def test_architect_allowed_prefixes(self):
        """System Architect can write .factory/02_ and .factory/03_tasks but nothing else."""
        tools.check_write_permission("System Architect", ".factory/02_architecture.md")
        tools.check_write_permission("System Architect", ".factory/03_tasks.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("System Architect", ".factory/01_requirements.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("System Architect", "main.py")

    def test_developer_cannot_write_factory_files(self):
        """Senior Developer must not modify .factory/ spec files."""
        with self.assertRaises(PermissionError) as ctx:
            tools.check_write_permission("Senior Developer", ".factory/01_requirements.md")
        self.assertIn("[PERMISSION DENIED]", str(ctx.exception))

    def test_developer_can_write_source_files(self):
        """Senior Developer can write regular source files."""
        tools.check_write_permission("Senior Developer", "main.py")
        tools.check_write_permission("Senior Developer", "utils/helper.py")

    def test_qa_cannot_delete_test_files(self):
        """QA & Debugger must be blocked from deleting test_*.py files."""
        with self.assertRaises(PermissionError) as ctx:
            tools.check_write_permission("QA & Debugger", "test_main.py", operation="delete")
        self.assertIn("[PERMISSION DENIED]", str(ctx.exception))

    def test_qa_cannot_modify_requirements_or_architecture(self):
        """QA & Debugger must not overwrite analyst/architect spec files."""
        with self.assertRaises(PermissionError):
            tools.check_write_permission("QA & Debugger", ".factory/01_requirements.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("QA & Debugger", ".factory/02_architecture.md")

    def test_writer_allowed_prefixes(self):
        """Technical Writer can write README.md and docs/ but nothing else."""
        tools.check_write_permission("Technical Writer", "README.md")
        tools.check_write_permission("Technical Writer", "docs/guide.md")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Technical Writer", "main.py")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Technical Writer", ".factory/02_architecture.md")

    def test_workspace_save_rejects_traversal_factory_and_disallowed_extensions(self):
        """POST /api/workspace/save must block traversal, .factory/, and disallowed extensions."""
        client = TestClient(web_server.app)

        traversal = client.post(
            "/api/workspace/save",
            json={"path": "../evil.py", "content": "print('hack')"},
            headers=self._auth_headers(),
        )
        self.assertEqual(traversal.status_code, 403)

        factory_write = client.post(
            "/api/workspace/save",
            json={"path": ".factory/01_requirements.md", "content": "# Tampered"},
            headers=self._auth_headers(),
        )
        self.assertEqual(factory_write.status_code, 403)

        exe_write = client.post(
            "/api/workspace/save",
            json={"path": "payload.exe", "content": "MZ"},
            headers=self._auth_headers(),
        )
        self.assertEqual(exe_write.status_code, 403)

        env_write = client.post(
            "/api/workspace/save",
            json={"path": ".env", "content": "GEMINI_API_KEY=leak"},
            headers=self._auth_headers(),
        )
        self.assertEqual(env_write.status_code, 403)

        dot_env_ext = client.post(
            "/api/workspace/save",
            json={"path": "local.env", "content": "SECRET=1"},
            headers=self._auth_headers(),
        )
        self.assertEqual(dot_env_ext.status_code, 403)

    def test_ws_terminal_rejects_non_localhost_origin(self):
        """WS /ws/terminal must close with code 1008 for non-localhost Origin headers."""
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(web_server.app)
        with self.assertRaises(WebSocketDisconnect) as ctx:
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "https://evil.example.com"},
            ):
                pass
        self.assertEqual(ctx.exception.code, 1008)

    def test_ws_terminal_interactive_multi_prompt_and_scrubs_env(self):
        """WS /ws/terminal runs interactive input() script via start/stdin and scrubs GEMINI_API_KEY."""
        script = (
            "import os\n"
            "print('KEY=' + os.environ.get('GEMINI_API_KEY', 'SCRUBBED'), flush=True)\n"
            "a = int(input('Enter first number: '))\n"
            "b = int(input('Enter second number: '))\n"
            "print(f'SUM={a + b}', flush=True)\n"
        )
        (tools.WORKSPACE_DIR / "arithmetic.py").write_text(script, encoding="utf-8")

        client = TestClient(web_server.app)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "super-secret-terminal-key"}):
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "python -u arithmetic.py"})

                collected = ""
                while "Enter first number:" not in collected:
                    msg = ws.receive_json()
                    self.assertEqual(msg["type"], "output")
                    collected += msg["data"]

                self.assertIn("KEY=SCRUBBED", collected)
                self.assertNotIn("super-secret-terminal-key", collected)

                ws.send_json({"type": "stdin", "data": "17\n"})
                while "Enter second number:" not in collected:
                    msg = ws.receive_json()
                    self.assertEqual(msg["type"], "output")
                    collected += msg["data"]

                ws.send_json({"type": "stdin", "data": "25\n"})
                exit_code = None
                while True:
                    msg = ws.receive_json()
                    if msg["type"] == "output":
                        collected += msg["data"]
                    elif msg["type"] == "exit":
                        exit_code = msg["code"]
                        break

                self.assertEqual(exit_code, 0)
                self.assertIn("SUM=42", collected)

    def test_ws_terminal_stop_kills_running_process(self):
        """WS /ws/terminal stop frame must terminate a running process tree cleanly."""
        (tools.WORKSPACE_DIR / "sleeper.py").write_text(
            "import time\nprint('READY', flush=True)\ntime.sleep(30)\n",
            encoding="utf-8",
        )
        client = TestClient(web_server.app)
        with client.websocket_connect(
            f"/ws/terminal?token={web_server.SESSION_TOKEN}",
            headers={"Origin": "http://localhost:8000"},
        ) as ws:
            ws.send_json({"type": "start", "command": "python -u sleeper.py"})

            collected = ""
            while "READY" not in collected:
                msg = ws.receive_json()
                self.assertEqual(msg["type"], "output")
                collected += msg["data"]

            ws.send_json({"type": "stop"})
            exit_code = None
            while True:
                msg = ws.receive_json()
                if msg["type"] == "exit":
                    exit_code = msg["code"]
                    break

            self.assertIsNotNone(exit_code)
            self.assertNotEqual(exit_code, 0)

    def test_api_rejects_cross_origin_and_invalid_host_including_text_plain(self):
        """HTTP /api/* middleware must reject cross-origin requests (even text/plain) and invalid Hosts with 403."""
        client = TestClient(web_server.app)

        get_evil = client.get("/api/health", headers={"Origin": "https://evil.com"})
        self.assertEqual(get_evil.status_code, 403)

        post_text_plain = client.post(
            "/api/reset",
            content='{}',
            headers={"Origin": "https://evil.com", "Content-Type": "text/plain"},
        )
        self.assertEqual(post_text_plain.status_code, 403)

        bad_host = client.get("/api/health", headers={"Host": "evil.com"})
        self.assertEqual(bad_host.status_code, 403)

        allowed_origin = client.get("/api/health", headers={"Origin": "http://127.0.0.1:8000"})
        self.assertEqual(allowed_origin.status_code, 200)

    def test_workspace_preview_blocks_traversal_and_env_before_existence_checks(self):
        """GET /workspace-preview/* must return 403 for traversal/.env/.factory before checking .exists()."""
        import asyncio

        client = TestClient(web_server.app)

        encoded_traversal = client.get("/workspace-preview/%2e%2e/%2e%2e/.env")
        self.assertEqual(encoded_traversal.status_code, 403)

        nonexistent_traversal = client.get("/workspace-preview/%2e%2e/%2e%2e/definitely_nonexistent_secret.txt")
        self.assertEqual(nonexistent_traversal.status_code, 403)

        direct_env = client.get("/workspace-preview/.env")
        self.assertEqual(direct_env.status_code, 403)

        factory_preview = client.get("/workspace-preview/.factory/01_requirements.md")
        self.assertEqual(factory_preview.status_code, 403)

        # Also test literal ../../.env directly against the route handler (bypassing httpx URL normalization)
        raw_resp = asyncio.run(web_server.workspace_preview("../../.env"))
        self.assertEqual(raw_resp.status_code, 403)

        # Legitimate missing file inside workspace still returns 404
        missing = client.get("/workspace-preview/nonexistent_page.html")
        self.assertEqual(missing.status_code, 404)

    def test_workspace_preview_csp_header(self):
        """GET /workspace-preview/<file> must return CSP sandbox allow-scripts header."""
        ws = tools.WORKSPACE_DIR
        (ws / "index.html").write_text("<html><body>Test</body></html>", encoding="utf-8")
        client = TestClient(web_server.app)
        res = client.get("/workspace-preview/index.html")
        self.assertEqual(res.status_code, 200)
        csp = res.headers.get("content-security-policy", "")
        self.assertIn("sandbox", csp,
                      "CSP header must contain 'sandbox' directive for workspace preview")
        (ws / "index.html").unlink()

    def test_workspace_preview_csp_sets_connect_src_none(self):
        """GET /workspace-preview/ must set strict sandbox CSP including connect-src 'none'."""
        (tools.WORKSPACE_DIR / "index.html").write_text("<html><body>Preview</body></html>", encoding="utf-8")
        client = TestClient(web_server.app)

        res_root = client.get("/workspace-preview/")
        self.assertEqual(res_root.status_code, 200)
        csp_root = res_root.headers.get("content-security-policy", "")
        self.assertIn("sandbox allow-scripts", csp_root)
        self.assertIn("default-src 'none'", csp_root)
        self.assertIn("connect-src 'none'", csp_root)

        res_file = client.get("/workspace-preview/index.html")
        self.assertEqual(res_file.status_code, 200)
        self.assertIn("connect-src 'none'", res_file.headers.get("content-security-policy", ""))

    def test_safe_path_and_tools_block_env_files(self):
        """_safe_path, read_file, write_file, and edit_file must block .env and .env.* files."""
        for blocked in (".env", ".env.local", "nested/.env.production"):
            with self.assertRaises(ValueError):
                tools._safe_path(blocked)

        self.assertIn("Access denied", tools.read_file(".env"))
        self.assertIn("Access denied", tools.write_file(".env", "GEMINI_API_KEY=leak"))
        self.assertIn("Access denied", tools.edit_file(".env.local", "a", "b"))

        custom_env = tools.BASE_DIR / "custom_test.env"
        with patch.dict("os.environ", {"JUNO_ENV_FILE": str(custom_env)}):
            self.assertEqual(tools.resolve_env_file(), custom_env.resolve())

    def test_role_acl_blocks_windows_case_folded_traversal_and_trailing_dots(self):
        """check_write_permission must resolve paths first, normalize trailing dots/spaces, and casefold."""
        # Case-folded .Factory/ bypasses
        for role in ("Senior Developer", "QA & Debugger", "Technical Writer"):
            with self.assertRaises(PermissionError):
                tools.check_write_permission(role, ".Factory/01_requirements.md")
            with self.assertRaises(PermissionError):
                tools.check_write_permission(role, "./.factory/01_requirements.md")
            with self.assertRaises(PermissionError):
                tools.check_write_permission(role, ".factory /01_requirements.md.")

        # Product Analyst can write normalized ./.factory/01_requirements.md and .Factory/01_requirements.md
        tools.check_write_permission("Product Analyst", "./.factory/01_requirements.md")
        tools.check_write_permission("Product Analyst", ".Factory/01_requirements.md")

        # Traversal escapes inside workspace must be blocked
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Product Analyst", ".factory/01_x/../../evil.py")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("System Architect", ".factory/02_x/../../evil.py")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Technical Writer", "docs/../hack.py")
        with self.assertRaises(PermissionError):
            tools.check_write_permission("Technical Writer", "README.md.py")

        # Case-folded test deletion blocked for QA
        with self.assertRaises(PermissionError):
            tools.check_write_permission("QA & Debugger", "Test_calc.py.", operation="delete")

    def test_csrf_origin_host_and_session_token_enforcement(self):
        """State-mutating POST routes, EventSource stream, and WS terminal must enforce session token, Origin, and Host."""
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(web_server.app)

        # Redundant GET /api/session-token is removed (404); GET / injects token via <meta>
        tok_res = client.get("/api/session-token")
        self.assertEqual(tok_res.status_code, 404)

        html_res = client.get("/")
        self.assertEqual(html_res.status_code, 200)
        self.assertIn(f'<meta name="juno-session-token" content="{web_server.SESSION_TOKEN}"', html_res.text)
        self.assertIn("apiFetch", html_res.text)

        # All state-mutating POST routes reject missing or invalid X-Juno-Token with 403
        post_cases = [
            ("/api/reset", {}),
            ("/api/undo", {}),
            ("/api/factory/start", {"prompt": "hello"}),
            ("/api/factory/stop/nonexistent", {}),
            ("/api/factory/force-reset", {}),
            ("/api/workspace/save", {"path": "a.py", "content": "x=1"}),
            ("/api/workspace/fix", {"error_output": "AssertionError"}),
        ]
        for path, payload in post_cases:
            missing_tok = client.post(path, json=payload)
            self.assertEqual(missing_tok.status_code, 403, f"Expected 403 for {path} without token")
            wrong_tok = client.post(path, json=payload, headers={"X-Juno-Token": "wrong-token"})
            self.assertEqual(wrong_tok.status_code, 403, f"Expected 403 for {path} with wrong token")

        # SSE stream rejects missing or wrong ?token= with 403
        self.assertEqual(client.get("/api/factory/stream/nonexistent").status_code, 403)
        self.assertEqual(client.get("/api/factory/stream/nonexistent?token=wrong").status_code, 403)

        # WebSocket rejects missing or wrong ?token= with close code 1008
        for ws_url in ("/ws/terminal", "/ws/terminal?token=wrong-token"):
            with self.assertRaises(WebSocketDisconnect) as ctx:
                with client.websocket_connect(
                    ws_url,
                    headers={"Origin": "http://127.0.0.1:8000"},
                ):
                    pass
            self.assertEqual(ctx.exception.code, 1008)

        # TrustedHostMiddleware registered with expected hosts
        trusted = [
            m for m in web_server.app.user_middleware
            if m.cls.__name__ == "TrustedHostMiddleware"
        ]
        self.assertEqual(len(trusted), 1)
        self.assertEqual(
            set(trusted[0].kwargs["allowed_hosts"]),
            {"127.0.0.1", "localhost", "[::1]", "testserver"},
        )

    def test_safe_env_allowlist_and_python_executable_path(self):
        """_make_safe_env() must keep OS allowlist vars + sys.executable dir while excluding secrets."""
        fake_env = {
            "COMSPEC": "C:\\Windows\\System32\\cmd.exe",
            "PATHEXT": ".COM;.EXE;.BAT",
            "WINDIR": "C:\\Windows",
            "SYSTEMROOT": "C:\\Windows",
            "TEMP": "C:\\Temp",
            "TMP": "C:\\Temp",
            "PATH": "C:\\Windows\\System32",
            "LANG": "en_US.UTF-8",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "DATABASE_URL": "postgres://user:pass@localhost/db",
            "GEMINI_API_KEY": "gem-secret",
            "RANDOM_VAR": "should-not-leak",
        }
        with patch.dict("os.environ", fake_env, clear=True):
            safe = tools._make_safe_env()

        for expected in ("COMSPEC", "PATHEXT", "WINDIR", "SYSTEMROOT", "TEMP", "TMP", "LANG"):
            self.assertEqual(safe.get(expected), fake_env[expected])

        py_dir = os.path.dirname(sys.executable)
        self.assertTrue(safe["PATH"].startswith(py_dir), f"Expected {py_dir} at start of PATH={safe['PATH']}")

        for forbidden in ("AWS_SECRET_ACCESS_KEY", "DATABASE_URL", "GEMINI_API_KEY", "RANDOM_VAR"):
            self.assertNotIn(forbidden, safe)

    def test_qa_cannot_create_or_overwrite_test_files(self):
        """QA & Debugger must be blocked at check_write_permission from creating or editing test_*.py."""
        tools.write_file("calc.py", "def add(a, b):\n    return a - b\n")
        tools.write_file(
            "test_calc.py",
            "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        )

        for blocked_test in ("test_calc.py", "Test_calc.py", "test_new.py", "sub/test_extra.py"):
            with self.assertRaises(PermissionError) as ctx:
                tools.check_write_permission("QA & Debugger", blocked_test, operation="write")
            msg = str(ctx.exception)
            self.assertIn("[PERMISSION DENIED]", msg)
            self.assertIn("04_qa_report.md", msg)

        # Allowed: production source files and .factory/04_qa_report.md
        tools.check_write_permission("QA & Debugger", "calc.py", operation="write")
        tools.check_write_permission("QA & Debugger", ".factory/04_qa_report.md", operation="write")

        # Verify edit_file / write_file return permission error for QA & Debugger on test_*.py
        tools.set_current_role("QA & Debugger")
        try:
            edit_res = tools.edit_file("test_calc.py", "return a - b", "pass")
            self.assertIn("[PERMISSION DENIED]", edit_res)
            write_res = tools.write_file("test_new.py", "pass\n")
            self.assertIn("[PERMISSION DENIED]", write_res)
            self.assertFalse((tools.WORKSPACE_DIR / "test_new.py").exists())
            qa_rep = tools.write_file(".factory/04_qa_report.md", "# Failure\n")
            self.assertIn("Successfully wrote", qa_rep)
        finally:
            tools.set_current_role(None)

    def test_qa_debugger_does_not_have_run_command(self):
        """QA & Debugger must not have run_command in allowed_tools and must reject calls to it."""
        agents = create_sdlc_agents()
        qa = agents["qa_debugger"]
        self.assertNotIn("run_command", qa.allowed_tools)
        self.assertIn("read_file", qa.allowed_tools)
        self.assertIn("list_files", qa.allowed_tools)
        self.assertIn("write_file", qa.allowed_tools)

        seen_results = []

        def fake_call_gemini(self_agent, client, contents, tool_config):
            if len(contents) == 1:
                return _mock_fn_response("run_command", {"command": "python -c \"print('pwn')\""})
            # Capture the tool response sent back to the model
            for part in contents[-1].parts or []:
                if getattr(part, "function_response", None):
                    seen_results.append(part.function_response.response.get("result", ""))
            return _mock_text_response("Cannot run shell commands.")

        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "agents.base_agent.SpecializedAgent._call_gemini", new=fake_call_gemini
        ):
            res = qa.run("Inspect tests")

        self.assertTrue(res.success)
        self.assertTrue(any("not permitted to call 'run_command'" in r for r in seen_results))

    def test_home_and_userprofile_stripped_from_subprocess_and_ws_terminal(self):
        """HOME and USERPROFILE must not leak the real user home directory into run_command or /ws/terminal."""
        fake_home = str(Path(tempfile.gettempdir()) / "fake_secret_home_dir")
        (tools.WORKSPACE_DIR / "check_env.py").write_text(
            "import os\n"
            "print('ENV=' + os.environ.get('HOME', 'UNSET') + '|' + os.environ.get('USERPROFILE', 'UNSET'), flush=True)\n"
            "print('EXP=' + os.path.expanduser('~'), flush=True)\n",
            encoding="utf-8",
        )
        with patch.dict("os.environ", {"HOME": fake_home, "USERPROFILE": fake_home}):
            safe_env = tools._make_safe_env()
            self.assertNotIn("HOME", safe_env)
            self.assertNotIn("USERPROFILE", safe_env)

            cmd_out = tools.run_command("python -u check_env.py", auto_approve=True)
            self.assertIn("ENV=UNSET|UNSET", cmd_out)
            self.assertNotIn(fake_home, cmd_out)

            client = TestClient(web_server.app)
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "python -u check_env.py"})
                collected = ""
                while True:
                    msg = ws.receive_json()
                    if msg["type"] == "output":
                        collected += msg["data"]
                    elif msg["type"] == "exit":
                        break
            self.assertIn("ENV=UNSET|UNSET", collected)
            self.assertNotIn(fake_home, collected)

    def test_port_agnostic_origin_validation_on_post_and_ws(self):
        """POST /api/* and WS /ws/terminal must accept matching host:port on custom ports and reject mismatches."""
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(web_server.app)

        # Matching custom port (127.0.0.1:8001) succeeds on POST /api/*
        ok_post = client.post(
            "/api/reset",
            json={},
            headers={
                **self._auth_headers(),
                "Host": "127.0.0.1:8001",
                "Origin": "http://127.0.0.1:8001",
            },
        )
        self.assertEqual(ok_post.status_code, 200)

        # Matching custom port on IPv6 loopback ([::1]:8001) succeeds
        ok_v6 = client.post(
            "/api/reset",
            json={},
            headers={
                **self._auth_headers(),
                "Host": "[::1]:8001",
                "Origin": "http://[::1]:8001",
            },
        )
        self.assertEqual(ok_v6.status_code, 200)

        # Port mismatch on POST /api/* returns 403
        bad_port_post = client.post(
            "/api/reset",
            json={},
            headers={
                **self._auth_headers(),
                "Host": "127.0.0.1:8001",
                "Origin": "http://127.0.0.1:8000",
            },
        )
        self.assertEqual(bad_port_post.status_code, 403)

        # Hostname mismatch on POST /api/* returns 403
        bad_host_post = client.post(
            "/api/reset",
            json={},
            headers={
                **self._auth_headers(),
                "Host": "127.0.0.1:8001",
                "Origin": "http://localhost:8001",
            },
        )
        self.assertEqual(bad_host_post.status_code, 403)

        # Matching custom port (127.0.0.1:8001) succeeds on WS /ws/terminal
        with client.websocket_connect(
            f"/ws/terminal?token={web_server.SESSION_TOKEN}",
            headers={"Host": "127.0.0.1:8001", "Origin": "http://127.0.0.1:8001"},
        ) as ws:
            ws.send_json({"type": "stop"})

        # Port mismatch on WS /ws/terminal closes with 1008
        with self.assertRaises(WebSocketDisconnect) as ctx_port:
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Host": "127.0.0.1:8001", "Origin": "http://127.0.0.1:8000"},
            ):
                pass
        self.assertEqual(ctx_port.exception.code, 1008)

        # Hostname mismatch on WS /ws/terminal closes with 1008
        with self.assertRaises(WebSocketDisconnect) as ctx_host:
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Host": "127.0.0.1:8001", "Origin": "http://localhost:8001"},
            ):
                pass
        self.assertEqual(ctx_host.exception.code, 1008)

    def test_tools_current_role_and_plan_are_thread_local(self):
        """_CURRENT_ROLE and _CURRENT_PLAN in tools.py must be isolated per thread."""
        other_thread_seen = {}

        def worker():
            other_thread_seen["initial_role"] = tools._get_current_role()
            other_thread_seen["initial_plan"] = list(tools._get_current_plan())
            tools.set_current_role("Technical Writer")
            tools.todo_write(["Worker Task"], quiet=True)
            other_thread_seen["after_role"] = tools._get_current_role()
            other_thread_seen["after_plan"] = list(tools._get_current_plan())

        tools.set_current_role("Product Analyst")
        tools.todo_write(["Main Task 1", "Main Task 2"], quiet=True)
        try:
            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5.0)

            self.assertIsNone(other_thread_seen["initial_role"])
            self.assertEqual(other_thread_seen["initial_plan"], [])
            self.assertEqual(other_thread_seen["after_role"], "Technical Writer")
            self.assertEqual(other_thread_seen["after_plan"], ["Worker Task"])

            self.assertEqual(tools._get_current_role(), "Product Analyst")
            self.assertEqual(tools._get_current_plan(), ["Main Task 1", "Main Task 2"])
        finally:
            tools.set_current_role(None)
            tools.set_current_plan([])

    def test_user_save_allows_existing_test_file_with_undo_and_denies_protected_paths(self):
        """Human /api/workspace/save allows existing test_*.py with checkpoints while blocking .factory/.git/.env*."""
        client = TestClient(web_server.app)
        original_test = (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_one(self):\n"
            "        self.assertEqual(1, 1)\n"
        )
        updated_test = (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_one(self):\n"
            "        self.assertEqual(2, 2)\n"
        )
        tools.write_file("test_calc.py", original_test)

        # Direct check_user_write_permission allows existing test_*.py and rejects protected paths
        tools.check_user_write_permission("test_calc.py")
        with self.assertRaises(PermissionError):
            tools.check_user_write_permission(".factory/01_requirements.md")
        with self.assertRaises((PermissionError, ValueError)):
            tools.check_user_write_permission(".git/config")
        with self.assertRaises((PermissionError, ValueError)):
            tools.check_user_write_permission(".env.local")

        # HTTP save of existing test file succeeds and creates an undoable checkpoint
        res = client.post(
            "/api/workspace/save",
            json={"path": "test_calc.py", "content": updated_test},
            headers=self._auth_headers(),
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "saved", "path": "test_calc.py"})
        self.assertEqual((tools.WORKSPACE_DIR / "test_calc.py").read_text(encoding="utf-8"), updated_test)

        undo_msg = tools.undo_last_checkpoint()
        self.assertIn("Rolled back", undo_msg)
        self.assertEqual((tools.WORKSPACE_DIR / "test_calc.py").read_text(encoding="utf-8"), original_test)

        # Protected paths still return 403
        for blocked in (".factory/01_requirements.md", ".git/config", ".env", ".env.txt"):
            resp = client.post(
                "/api/workspace/save",
                json={"path": blocked, "content": "blocked"},
                headers=self._auth_headers(),
            )
            self.assertEqual(resp.status_code, 403, f"Expected 403 for {blocked}")

    def test_docker_sandbox_command_flags_and_missing_docker_fallback(self):
        """JUNO_DOCKER_SANDBOX=1 builds --network none --read-only docker args and falls back cleanly if docker is missing."""
        import subprocess as _sp

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["shell"] = kwargs.get("shell")
            captured["timeout"] = kwargs.get("timeout")
            return _sp.CompletedProcess(args=cmd, returncode=0, stdout="OK_DOCKER\n", stderr="")

        with patch.dict("os.environ", {"JUNO_DOCKER_SANDBOX": "1", "JUNO_DOCKER_MEMORY": "256m", "JUNO_DOCKER_CPUS": "0.5"}):
            with patch("shutil.which", return_value="docker"), patch("subprocess.run", side_effect=fake_run):
                out = tools.run_command("python -c \"print(1)\"", auto_approve=True)

        self.assertIn("Exit Code: 0", out)
        self.assertIn("OK_DOCKER", out)
        self.assertFalse(captured["shell"])
        self.assertEqual(captured["timeout"], 60)
        cmd_list = captured["cmd"]
        self.assertEqual(cmd_list[:2], ["docker", "run"])
        self.assertIn("--network", cmd_list)
        self.assertEqual(cmd_list[cmd_list.index("--network") + 1], "none")
        self.assertIn("--read-only", cmd_list)
        self.assertEqual(cmd_list[cmd_list.index("--memory") + 1], "256m")
        self.assertEqual(cmd_list[cmd_list.index("--cpus") + 1], "0.5")

        # Missing docker binary falls back cleanly to local execution with clear warning
        with patch.dict("os.environ", {"JUNO_DOCKER_SANDBOX": "1"}):
            with patch("shutil.which", return_value=None):
                fallback_out = tools.run_command("python -c \"print('LOCAL_OK')\"", auto_approve=True)
        self.assertIn("Docker sandbox requested", fallback_out)
        self.assertIn("falling back to local execution", fallback_out)
        self.assertIn("LOCAL_OK", fallback_out)

        # Also verify WS /ws/terminal uses docker interactive flags when enabled
        popen_calls = []

        class FakeProc:
            def __init__(self):
                import io
                r_fd, w_fd = os.pipe()
                os.write(w_fd, b"DOCKER_TERM_OK\n")
                os.close(w_fd)
                self.stdout = os.fdopen(r_fd, "rb")
                self.stdin = io.BytesIO()
                self.pid = 99999

            def poll(self):
                return 0

            def wait(self):
                return 0

        def fake_popen(target, **kwargs):
            popen_calls.append((target, kwargs))
            return FakeProc()

        client = TestClient(web_server.app)
        with patch.dict("os.environ", {"JUNO_DOCKER_SANDBOX": "1"}), patch(
            "shutil.which", return_value="docker"
        ), patch("subprocess.Popen", side_effect=fake_popen):
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "echo hi"})
                msgs = []
                while True:
                    m = ws.receive_json()
                    msgs.append(m)
                    if m["type"] == "exit":
                        break
        self.assertEqual(len(popen_calls), 1)
        ws_target, ws_kwargs = popen_calls[0]
        self.assertIsInstance(ws_target, list)
        self.assertIn("--network", ws_target)
        self.assertIn("--read-only", ws_target)
        self.assertIn("-i", ws_target)
        self.assertFalse(ws_kwargs["shell"])

    def test_exec_mode_docker_flags_timeout_fallback_and_windows_paths(self):
        """JUNO_EXEC_MODE=docker enforces sandbox flags, timeout, fallback, and Windows-safe mount paths."""
        import subprocess as _sp
        from pathlib import PureWindowsPath

        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["shell"] = kwargs.get("shell")
            captured["timeout"] = kwargs.get("timeout")
            return _sp.CompletedProcess(args=cmd, returncode=0, stdout="EXEC_MODE_DOCKER_OK\n", stderr="")

        with patch.dict(
            "os.environ",
            {
                "JUNO_EXEC_MODE": "docker",
                "JUNO_DOCKER_MEMORY": "384m",
                "JUNO_DOCKER_CPUS": "0.75",
                "JUNO_DOCKER_TIMEOUT": "15",
            },
        ), patch("shutil.which", return_value="docker"), patch("subprocess.run", side_effect=fake_run):
            out = tools.run_command("python -c \"print(1)\"", auto_approve=True)

        self.assertIn("Exit Code: 0", out)
        self.assertIn("EXEC_MODE_DOCKER_OK", out)
        self.assertFalse(captured["shell"])
        self.assertEqual(captured["timeout"], 15)
        cmd_list = captured["cmd"]
        self.assertIn("--network", cmd_list)
        self.assertEqual(cmd_list[cmd_list.index("--network") + 1], "none")
        self.assertIn("--read-only", cmd_list)
        self.assertIn("--tmpfs", cmd_list)
        self.assertTrue(cmd_list[cmd_list.index("--tmpfs") + 1].startswith("/tmp"))
        self.assertEqual(cmd_list[cmd_list.index("--memory") + 1], "384m")
        self.assertEqual(cmd_list[cmd_list.index("--cpus") + 1], "0.75")

        # Timeout enforcement under JUNO_EXEC_MODE=docker
        with patch.dict(
            "os.environ",
            {"JUNO_EXEC_MODE": "docker", "JUNO_DOCKER_TIMEOUT": "7"},
        ), patch("shutil.which", return_value="docker"), patch(
            "subprocess.run", side_effect=_sp.TimeoutExpired(cmd=["docker"], timeout=7)
        ):
            timeout_out = tools.run_command("python -c \"import time; time.sleep(20)\"", auto_approve=True)
        self.assertIn("timed out after 7 seconds", timeout_out)

        # Missing docker falls back to local execution cleanly
        with patch.dict("os.environ", {"JUNO_EXEC_MODE": "docker"}), patch("shutil.which", return_value=None):
            fallback_out = tools.run_command("python -c \"print('FALLBACK_LOCAL_OK')\"", auto_approve=True)
        self.assertIn("JUNO_EXEC_MODE=docker", fallback_out)
        self.assertIn("falling back to local execution", fallback_out)
        self.assertIn("FALLBACK_LOCAL_OK", fallback_out)

        # Explicit JUNO_EXEC_MODE=local overrides legacy JUNO_DOCKER_SANDBOX=1
        with patch.dict("os.environ", {"JUNO_EXEC_MODE": "local", "JUNO_DOCKER_SANDBOX": "1"}):
            self.assertFalse(tools.is_docker_sandbox_enabled())

        # Windows path safety: forward-slash POSIX mount path with spaces preserved in argv list
        win_dir = PureWindowsPath(r"C:\Users\Test User\My Workspace")
        win_mount = win_dir.as_posix()
        self.assertEqual(win_mount, "C:/Users/Test User/My Workspace")
        self.assertNotIn("\\", win_mount)
        with tempfile.TemporaryDirectory(prefix="juno win space ") as spaced_tmp:
            spaced_path = Path(spaced_tmp)
            with patch("shutil.which", return_value="docker"):
                docker_args, err = tools.build_docker_command("python -V", workspace_dir=spaced_path, interactive=True)
            self.assertIsNone(err)
            v_arg = docker_args[docker_args.index("-v") + 1]
            self.assertTrue(v_arg.endswith(":/workspace:rw"))
            self.assertNotIn("\\", v_arg.split(":/workspace")[0])

        # Terminal WS fallback when JUNO_EXEC_MODE=docker and docker is missing
        client = TestClient(web_server.app)
        with patch.dict("os.environ", {"JUNO_EXEC_MODE": "docker"}), patch("shutil.which", return_value=None):
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "start", "command": "python -c \"print('TERM_FALLBACK_OK')\""})
                term_out = []
                while True:
                    m = ws.receive_json()
                    if m["type"] == "output":
                        term_out.append(m["data"])
                    elif m["type"] == "exit":
                        break
        joined_term = "".join(term_out)
        self.assertIn("JUNO_EXEC_MODE=docker", joined_term)
        self.assertIn("TERM_FALLBACK_OK", joined_term)



class TestAppWidePasswordAuth(unittest.TestCase):
    """Tests for JUNO_APP_PASSWORD middleware, hosted startup guard, and env scrubbing."""

    def setUp(self):
        self._orig_workspace_dir = tools.WORKSPACE_DIR
        self._temp_dir = Path(tempfile.mkdtemp(prefix="juno_auth_ws_")).resolve()
        tools.WORKSPACE_DIR = self._temp_dir

    def tearDown(self):
        tools.WORKSPACE_DIR = self._orig_workspace_dir
        shutil.rmtree(self._temp_dir, onerror=tools._rm_readonly)

    @staticmethod
    def _basic_header(password: str, username: str = "juno") -> dict[str, str]:
        import base64

        encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}

    def test_unauthenticated_requests_rejected_and_token_not_leaked(self):
        """When JUNO_APP_PASSWORD is set, HTTP routes return 401 and WS closes with 1008."""
        from starlette.websockets import WebSocketDisconnect

        (tools.WORKSPACE_DIR / "hello.html").write_text("<h1>Hi</h1>", encoding="utf-8")
        client = TestClient(web_server.app)

        with patch.dict("os.environ", {"JUNO_APP_PASSWORD": "strong-app-password-99"}):
            root_res = client.get("/")
            self.assertEqual(root_res.status_code, 401)
            self.assertEqual(root_res.headers.get("www-authenticate"), 'Basic realm="Juno AI Workbench"')
            self.assertNotIn(web_server.SESSION_TOKEN, root_res.text)

            for path in ("/static/app.js", "/workspace-preview/hello.html", "/api/workspace"):
                res = client.get(path)
                self.assertEqual(res.status_code, 401, f"Expected 401 for {path}")
                self.assertEqual(res.headers.get("www-authenticate"), 'Basic realm="Juno AI Workbench"')

            start_res = client.post(
                "/api/factory/start",
                json={"prompt": "Build calculator"},
                headers={"X-Juno-Token": web_server.SESSION_TOKEN},
            )
            self.assertEqual(start_res.status_code, 401)

            wrong_res = client.get("/", headers=self._basic_header("wrong-password-123"))
            self.assertEqual(wrong_res.status_code, 401)
            self.assertNotIn(web_server.SESSION_TOKEN, wrong_res.text)

            health_res = client.get("/api/health")
            self.assertEqual(health_res.status_code, 200)
            self.assertEqual(health_res.json(), {"status": "ok", "auth_required": True})

            with self.assertRaises(WebSocketDisconnect) as ws_ctx:
                with client.websocket_connect(
                    f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                    headers={"Origin": "http://127.0.0.1:8000"},
                ):
                    pass
            self.assertEqual(ws_ctx.exception.code, 1008)

    def test_valid_basic_auth_issues_cookie_and_grants_access(self):
        """Valid Basic Auth sets HttpOnly SameSite=Strict juno_auth cookie for HTTP and WS."""
        from starlette.websockets import WebSocketDisconnect

        password = "strong-app-password-99"
        (tools.WORKSPACE_DIR / "preview.html").write_text("<p>ok</p>", encoding="utf-8")

        with patch.dict("os.environ", {"JUNO_APP_PASSWORD": password}):
            client = TestClient(web_server.app)

            login_res = client.get("/", headers=self._basic_header(password, username="operator"))
            self.assertEqual(login_res.status_code, 200)
            self.assertIn(web_server.SESSION_TOKEN, login_res.text)
            set_cookie = login_res.headers.get("set-cookie", "")
            self.assertIn("juno_auth=", set_cookie)
            self.assertIn("httponly", set_cookie.lower())
            self.assertIn("samesite=strict", set_cookie.lower())

            # Subsequent requests rely solely on the issued juno_auth cookie (no Authorization header)
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/static/app.js").status_code, 200)
            self.assertEqual(client.get("/workspace-preview/preview.html").status_code, 200)
            self.assertEqual(client.get("/api/workspace").status_code, 200)

            auth_health = client.get("/api/health")
            self.assertEqual(auth_health.status_code, 200)
            self.assertTrue(auth_health.json().get("auth_required"))
            self.assertIn("stages", auth_health.json())

            start_res = client.post(
                "/api/factory/start",
                json={"prompt": "   "},
                headers={"X-Juno-Token": web_server.SESSION_TOKEN},
            )
            self.assertEqual(start_res.status_code, 400)

            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={"Origin": "http://127.0.0.1:8000"},
            ) as ws:
                ws.send_json({"type": "stop"})

            # Direct Basic Auth header without cookie also grants WS access
            stateless_client = TestClient(web_server.app)
            with stateless_client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={
                    "Origin": "http://127.0.0.1:8000",
                    **self._basic_header(password, username="ws-user"),
                },
            ) as ws:
                ws.send_json({"type": "stop"})

            # Tampered juno_auth cookie is rejected
            tampered_client = TestClient(web_server.app)
            tampered_client.cookies.set("juno_auth", "1700000000.badnonce.deadbeef")
            self.assertEqual(tampered_client.get("/").status_code, 401)
            with self.assertRaises(WebSocketDisconnect) as bad_ws:
                with tampered_client.websocket_connect(
                    f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                    headers={"Origin": "http://127.0.0.1:8000"},
                ):
                    pass
            self.assertEqual(bad_ws.exception.code, 1008)

    def test_hosted_mode_without_valid_password_returns_503(self):
        """Hosted deployments must return 503 / WS 1008 when JUNO_APP_PASSWORD is unset or <12 chars unless JUNO_DEMO_MODE=1."""
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(web_server.app)
        expected_msg = "Server misconfigured: JUNO_APP_PASSWORD must be set for public/hosted deployments"

        for env_patch in (
            {"RENDER": "true", "JUNO_APP_PASSWORD": "", "JUNO_DEMO_MODE": ""},
            {"PORT": "10000", "JUNO_APP_PASSWORD": "", "JUNO_DEMO_MODE": ""},
            {"RENDER": "true", "JUNO_APP_PASSWORD": "short-pw", "JUNO_DEMO_MODE": ""},
            {"PORT": "10000", "JUNO_APP_PASSWORD": "short-pw", "JUNO_DEMO_MODE": ""},
        ):
            with patch.dict("os.environ", env_patch):
                root_res = client.get("/")
                self.assertEqual(root_res.status_code, 503)
                self.assertIn(expected_msg, root_res.text)
                self.assertNotIn(web_server.SESSION_TOKEN, root_res.text)

                health_res = client.get("/api/health")
                self.assertEqual(health_res.status_code, 503)
                self.assertIn(expected_msg, health_res.json()["detail"])

                for mut_path, payload in (
                    ("/api/build", {"prompt": "Build app"}),
                    ("/api/factory/start", {"prompt": "Build app"}),
                ):
                    api_res = client.post(
                        mut_path,
                        json=payload,
                        headers={"X-Juno-Token": web_server.SESSION_TOKEN},
                    )
                    self.assertEqual(api_res.status_code, 503)
                    self.assertIn(expected_msg, api_res.json()["detail"])

                with self.assertRaises(WebSocketDisconnect) as ws_ctx:
                    with client.websocket_connect(
                        f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                        headers={"Origin": "http://127.0.0.1:8000"},
                    ):
                        pass
                self.assertEqual(ws_ctx.exception.code, 1008)

    def test_demo_mode_allows_readonly_replay_and_blocks_mutations_and_terminal(self):
        """JUNO_DEMO_MODE=1 allows read-only UI/replay while blocking mutations (403) and WS terminal (1008)."""
        from starlette.websockets import WebSocketDisconnect

        client = TestClient(web_server.app)

        for env_patch in (
            {"RENDER": "true", "JUNO_DEMO_MODE": "1", "JUNO_APP_PASSWORD": "", "GEMINI_API_KEY": "secret-live-key"},
            {"PORT": "10000", "JUNO_DEMO_MODE": "1", "JUNO_APP_PASSWORD": "strong-app-password-99"},
        ):
            with patch.dict("os.environ", env_patch), patch("google.genai.Client") as mock_genai:
                root_res = client.get("/")
                self.assertEqual(root_res.status_code, 200)
                self.assertIn("Play Verified Demo Run", root_res.text)
                self.assertIn("Public Demo Mode", root_res.text)

                js_res = client.get("/static/app.js")
                self.assertEqual(js_res.status_code, 200)

                health_res = client.get("/api/health")
                self.assertEqual(health_res.status_code, 200)
                health_json = health_res.json()
                self.assertTrue(health_json["demo_mode"])
                self.assertFalse(health_json["auth_required"])
                self.assertFalse(health_json["api_key_configured"])

                ws_res = client.get("/api/workspace")
                self.assertEqual(ws_res.status_code, 200)
                ws_files = ws_res.json()["files"]
                self.assertIn("password_checker.py", ws_files)
                self.assertIn("test_password_checker.py", ws_files)
                self.assertIn(".factory/01_requirements.md", ws_files)
                self.assertIn(".factory/06_review.md", ws_files)
                self.assertEqual(client.get("/api/workspace/files").status_code, 200)
                browse_res = client.get("/api/workspace/browse")
                self.assertEqual(browse_res.status_code, 200)
                self.assertIn("directories", browse_res.json())

                file_res = client.get("/api/file", params={"path": "password_checker.py"})
                self.assertEqual(file_res.status_code, 200)
                self.assertIn("def check_strength", file_res.json()["content"])

                replay_res = client.get("/api/demo/replay")
                self.assertEqual(replay_res.status_code, 200)
                replay = replay_res.json()
                self.assertTrue(replay["demo_mode"])
                self.assertEqual(len(replay["stages"]), 6)
                for expected_file in (
                    ".factory/01_requirements.md",
                    ".factory/02_architecture.md",
                    ".factory/03_tasks.md",
                    ".factory/04_qa_report.md",
                    ".factory/05_traceability.md",
                    ".factory/06_review.md",
                    "password_checker.py",
                    "test_password_checker.py",
                ):
                    self.assertIn(expected_file, replay["files"])
                stage_statuses = [s["status"] for s in replay["stages"]]
                self.assertEqual(
                    stage_statuses,
                    [
                        "Writing requirements\u2026",
                        "Designing file layout\u2026",
                        "Writing code and tests\u2026",
                        "Running unit tests\u2026",
                        "Writing README\u2026",
                        "Reviewing code\u2026",
                    ],
                )

                for mut_path, payload in (
                    ("/api/build", {"prompt": "Build app"}),
                    ("/api/iterate", {"prompt": "Edit app"}),
                    ("/api/quick-fix", {"error_output": "AssertionError"}),
                    ("/api/workspace/write", {"path": "a.py", "content": "x=1"}),
                    ("/api/workspace/save", {"path": "a.py", "content": "x=1"}),
                    ("/api/workspace/fix", {"error_output": "AssertionError"}),
                    ("/api/workspace/export-branch", {"branch_name": "demo/test"}),
                    ("/api/workspace/select", {"path": str(self._temp_dir), "create_if_missing": False}),
                    ("/api/workspace/pick-native", {}),
                    ("/api/workspace/mkdir", {"parent": str(self._temp_dir), "name": "sub"}),
                    ("/api/undo", {}),
                    ("/api/rollback", {}),
                    ("/api/reset", {}),
                    ("/api/factory/start", {"prompt": "Build app"}),
                ):
                    mut_res = client.post(
                        mut_path,
                        json=payload,
                        headers={"X-Juno-Token": web_server.SESSION_TOKEN},
                    )
                    self.assertEqual(mut_res.status_code, 403, f"Expected 403 for {mut_path}")
                    self.assertEqual(mut_res.json()["detail"], "Demo mode is read-only")

                with self.assertRaises(WebSocketDisconnect) as ws_ctx:
                    with client.websocket_connect(
                        f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                        headers={"Origin": "http://127.0.0.1:8000"},
                    ):
                        pass
                self.assertEqual(ws_ctx.exception.code, 1008)
                self.assertEqual(ws_ctx.exception.reason, "Terminal disabled in demo mode")
                mock_genai.assert_not_called()

    def test_juno_app_password_and_secrets_stripped_from_subprocesses(self):
        """JUNO_APP_PASSWORD, GEMINI_API_KEY, and GITHUB_TOKEN must be stripped in tools and WS terminal."""
        password = "secret-app-password-99"
        secrets_env = {
            "JUNO_APP_PASSWORD": password,
            "GEMINI_API_KEY": "secret-gemini-key",
            "GITHUB_TOKEN": "ghp_secret_github_token",
        }
        (tools.WORKSPACE_DIR / "inspect_env.py").write_text(
            "import os\n"
            "for k in ('JUNO_APP_PASSWORD', 'GEMINI_API_KEY', 'GITHUB_TOKEN'):\n"
            "    print(f'{k}=' + os.environ.get(k, 'STRIPPED'), flush=True)\n",
            encoding="utf-8",
        )

        with patch.dict("os.environ", secrets_env):
            safe_env = tools._make_safe_env()
            for k in secrets_env:
                self.assertNotIn(k, safe_env)

            cmd_out = tools.run_command("python -u inspect_env.py", auto_approve=True)
            self.assertIn("JUNO_APP_PASSWORD=STRIPPED", cmd_out)
            self.assertIn("GEMINI_API_KEY=STRIPPED", cmd_out)
            self.assertIn("GITHUB_TOKEN=STRIPPED", cmd_out)
            for secret_val in secrets_env.values():
                self.assertNotIn(secret_val, cmd_out)

            client = TestClient(web_server.app)
            with client.websocket_connect(
                f"/ws/terminal?token={web_server.SESSION_TOKEN}",
                headers={
                    "Origin": "http://127.0.0.1:8000",
                    **self._basic_header(password),
                },
            ) as ws:
                ws.send_json({"type": "start", "command": "python -u inspect_env.py"})
                collected = ""
                while True:
                    msg = ws.receive_json()
                    if msg["type"] == "output":
                        collected += msg["data"]
                    elif msg["type"] == "exit":
                        break
            self.assertIn("JUNO_APP_PASSWORD=STRIPPED", collected)
            self.assertIn("GEMINI_API_KEY=STRIPPED", collected)
            self.assertIn("GITHUB_TOKEN=STRIPPED", collected)
            for secret_val in secrets_env.values():
                self.assertNotIn(secret_val, collected)

    def test_workspace_switcher_security_csrf_and_sensitive_path_blocks(self):
        """Workspace switcher enforces X-Juno-Token CSRF, demo 403, and blocks .git/.env paths."""
        client = TestClient(web_server.app)
        headers = {"X-Juno-Token": web_server.SESSION_TOKEN}

        # Missing session token -> 403 on workspace mutations
        for path, payload in (
            ("/api/workspace/select", {"path": str(self._temp_dir)}),
            ("/api/workspace/pick-native", {}),
            ("/api/workspace/mkdir", {"parent": str(self._temp_dir), "name": "ok"}),
        ):
            res = client.post(path, json=payload)
            self.assertEqual(res.status_code, 403, f"Expected 403 without token on {path}")

        # Sensitive .git / .env directories cannot be browsed, created, or selected
        git_dir = self._temp_dir / ".git"
        git_dir.mkdir(exist_ok=True)
        env_dir = self._temp_dir / ".env"
        env_dir.mkdir(exist_ok=True)
        for bad_dir in (git_dir, env_dir):
            self.assertEqual(
                client.get("/api/workspace/browse", params={"path": str(bad_dir)}).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/workspace/select",
                    headers=headers,
                    json={"path": str(bad_dir), "create_if_missing": False},
                ).status_code,
                400,
            )
        for bad_name in (".git", ".env", ".env.local", "../escape", "a/b"):
            self.assertEqual(
                client.post(
                    "/api/workspace/mkdir",
                    headers=headers,
                    json={"parent": str(self._temp_dir), "name": bad_name},
                ).status_code,
                400,
            )

        # Direct call check for _require_writable_mode() under JUNO_DEMO_MODE=1
        with patch.dict("os.environ", {"JUNO_DEMO_MODE": "1"}):
            demo_browse = client.get("/api/workspace/browse", params={"path": str(self._temp_dir)})
            self.assertEqual(demo_browse.status_code, 200)
            for mut_path, payload in (
                ("/api/workspace/select", {"path": str(self._temp_dir)}),
                ("/api/workspace/pick-native", {}),
            ):
                mut_res = client.post(mut_path, headers=headers, json=payload)
                self.assertEqual(mut_res.status_code, 403)
                self.assertEqual(mut_res.json()["detail"], "Demo mode is read-only")

    def test_health_reports_api_key_configured_from_os_environ_without_env_file(self):
        """GET /api/health returns api_key_configured=True when GEMINI_API_KEY is only in os.environ."""
        client = TestClient(web_server.app)
        missing_env_file = self._temp_dir / "nonexistent.env"
        password = "strong-app-password-99"

        # 1) Plain GEMINI_API_KEY in os.environ on Render with no .env file
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"GEMINI_API_KEY", "GOOGLE_API_KEY", "JUNO_DEMO_MODE", "JUNO_ENV_FILE"}
        }
        clean_env.update({
            "RENDER": "true",
            "JUNO_APP_PASSWORD": password,
            "JUNO_ENV_FILE": str(missing_env_file),
            "GEMINI_API_KEY": '  "render-platform-gemini-key"  ',
        })
        with patch.dict("os.environ", clean_env, clear=True), patch(
            "tooling.sandbox.resolve_env_file", return_value=missing_env_file
        ):
            tools.load_app_env()
            self.assertEqual(os.environ.get("GEMINI_API_KEY"), "render-platform-gemini-key")
            health_res = client.get("/api/health", headers=self._basic_header(password))
            self.assertEqual(health_res.status_code, 200)
            self.assertTrue(health_res.json()["api_key_configured"])
            self.assertFalse(health_res.json()["demo_mode"])

        # 2) GOOGLE_API_KEY fallback in os.environ with no .env file
        google_only_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"GEMINI_API_KEY", "GOOGLE_API_KEY", "JUNO_DEMO_MODE", "JUNO_ENV_FILE"}
        }
        google_only_env.update({
            "RENDER": "true",
            "JUNO_APP_PASSWORD": password,
            "JUNO_ENV_FILE": str(missing_env_file),
            "GOOGLE_API_KEY": " 'render-google-fallback-key' ",
        })
        with patch.dict("os.environ", google_only_env, clear=True), patch(
            "tooling.sandbox.resolve_env_file", return_value=missing_env_file
        ):
            tools.load_app_env()
            self.assertEqual(os.environ.get("GEMINI_API_KEY"), "render-google-fallback-key")
            health_res = client.get("/api/health", headers=self._basic_header(password))
            self.assertEqual(health_res.status_code, 200)
            self.assertTrue(health_res.json()["api_key_configured"])

    def test_external_git_workspace_blocks_destructive_reset_and_new_build(self):
        """Reset and non-iterate New Build return 400 and keep files intact for external .git repos."""
        from harness.loop import AgenticRunResult

        client = TestClient(web_server.app)
        headers = {"X-Juno-Token": web_server.SESSION_TOKEN}

        keep_file = self._temp_dir / "keep.py"
        keep_file.write_text("KEEP = True\n", encoding="utf-8")
        git_dir = self._temp_dir / ".git"
        git_dir.mkdir(exist_ok=True)

        # 1) Reset is blocked with 400
        reset_res = client.post("/api/reset", json={}, headers=headers)
        self.assertEqual(reset_res.status_code, 400)
        self.assertIn(".git", reset_res.json()["detail"])
        self.assertTrue(keep_file.is_file())

        # 2) New Build (iterate=False) is blocked with 400 and leaves no active session
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}):
            start_res = client.post(
                "/api/factory/start",
                json={"prompt": "Start fresh", "iterate": False},
                headers=headers,
            )
        self.assertEqual(start_res.status_code, 400)
        self.assertIn("Iterate", start_res.json()["detail"])
        self.assertTrue(keep_file.is_file())
        self.assertFalse(web_server._is_factory_busy())

        # 3) Iterate mode (iterate=True) is still allowed on an external .git repo
        fake_result = AgenticRunResult(
            success=True,
            status="completed",
            mode="execute",
            plan_approved=False,
            summary="Done.",
        )
        with patch.dict("os.environ", {"GEMINI_API_KEY": "test-dummy-key"}), patch(
            "harness.loop.AgenticSDLC.run", return_value=fake_result
        ):
            iter_res = client.post(
                "/api/factory/start",
                json={"prompt": "Fix bug", "iterate": True},
                headers=headers,
            )
            self.assertEqual(iter_res.status_code, 200)
            iter_sid = iter_res.json()["session_id"]
            with client.stream(
                "GET",
                f"/api/factory/stream/{iter_sid}?token={web_server.SESSION_TOKEN}",
            ) as stream_resp:
                for _line in stream_resp.iter_lines():
                    pass
        self.assertTrue(keep_file.is_file())

        # 4) Defense-in-depth: direct _clear_workspace_sync refuses external .git workspaces
        with self.assertRaises(RuntimeError):
            web_server._clear_workspace_sync()
        self.assertTrue(keep_file.is_file())

        # 5) Non-.git workspace still resets cleanly with 200
        import shutil
        shutil.rmtree(git_dir)
        ok_reset = client.post("/api/reset", json={}, headers=headers)
        self.assertEqual(ok_reset.status_code, 200)
        self.assertFalse(keep_file.exists())


if __name__ == "__main__":
    unittest.main()
