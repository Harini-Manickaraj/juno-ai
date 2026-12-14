import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import tools
import web_server


class TestExportBranchOffline(unittest.TestCase):
    """Comprehensive offline tests for Phase 1-4 Git branch and GitHub PR export."""

    def setUp(self) -> None:
        self._orig_workspace_dir = tools.WORKSPACE_DIR
        self._tmp = tempfile.TemporaryDirectory(prefix="juno_phase4_export_")
        self.root = Path(self._tmp.name).resolve()
        self.ws_dir = self.root / "workspace"
        self.ws_dir.mkdir(parents=True, exist_ok=True)
        tools.WORKSPACE_DIR = self.ws_dir

        self.origin_bare = self.root / "origin.git"
        self.target_repo = self.root / "target_repo"

        self._git(self.root, "init", "--bare", "-b", "main", str(self.origin_bare))
        self.target_repo.mkdir(parents=True, exist_ok=True)
        self._git(self.target_repo, "init", "-b", "main")
        self._git(self.target_repo, "config", "user.name", "Repo Owner")
        self._git(self.target_repo, "config", "user.email", "owner@example.com")
        (self.target_repo / "README.md").write_text("# Target Repo\n", encoding="utf-8")
        self._git(self.target_repo, "add", "README.md")
        self._git(self.target_repo, "commit", "-m", "chore: initial commit")
        self._git(self.target_repo, "remote", "add", "origin", str(self.origin_bare))

        init_bundle = self.root / "init.bundle"
        self._git(self.target_repo, "bundle", "create", str(init_bundle), "main")
        self._git(self.origin_bare, "bundle", "unbundle", str(init_bundle))
        main_sha = self._git(self.target_repo, "rev-parse", "main").stdout.strip()
        self._git(self.origin_bare, "update-ref", "refs/heads/main", main_sha)

    def tearDown(self) -> None:
        tools.WORKSPACE_DIR = self._orig_workspace_dir
        self._tmp.cleanup()

    @staticmethod
    def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(repo),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )

    def _populate_workspace(self, review_text: str = "VERDICT: APPROVED\nLooks clean.\n") -> None:
        tools.write_file("app.py", "def greet() -> str:\n    return 'hello'\n")
        tools.write_file("pkg/util.py", "VERSION = '1.0.0'\n")
        factory_dir = self.ws_dir / ".factory"
        factory_dir.mkdir(exist_ok=True)
        (factory_dir / "01_requirements.md").write_text("# Requirements\n- FR-1\n", encoding="utf-8")
        (factory_dir / "05_traceability.md").write_text("# Traceability\nFR-1 -> app.py\n", encoding="utf-8")
        (factory_dir / "06_review.md").write_text(review_text, encoding="utf-8")

    def test_a_rejects_invalid_and_unsafe_branch_names(self) -> None:
        self._populate_workspace()
        for bad_name in ("../evil", "--delete", "bad branch", "", "   "):
            res = tools.export_workspace_to_branch(bad_name, target_repo_dir=self.target_repo)
            self.assertFalse(res["ok"], f"Expected invalid branch {bad_name!r} to fail")
            self.assertTrue(res["error"])

    def test_b_blocks_changes_requested_review_unless_forced(self) -> None:
        self._populate_workspace(
            review_text="VERDICT: CHANGES_REQUESTED\nBLOCKING: Missing error handling.\n"
        )
        blocked = tools.export_workspace_to_branch("juno/build-blocked", target_repo_dir=self.target_repo)
        self.assertFalse(blocked["ok"])
        self.assertIn("CHANGES_REQUESTED", str(blocked["error"]))

        forced = tools.export_workspace_to_branch(
            "juno/build-forced",
            target_repo_dir=self.target_repo,
            force=True,
        )
        self.assertTrue(forced["ok"], forced)
        self.assertEqual(forced["branch"], "juno/build-forced")

    def test_c_blocks_dirty_target_repository(self) -> None:
        self._populate_workspace()
        (self.target_repo / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
        res = tools.export_workspace_to_branch("juno/build-dirty", target_repo_dir=self.target_repo)
        self.assertFalse(res["ok"])
        self.assertIn("not clean", str(res["error"]).lower())

    def test_d_export_commits_sources_and_governance_restores_main_and_pushes(self) -> None:
        self._populate_workspace()
        branch = "juno/build-20261214-1010"
        real_target_git = tools._target_git
        push_calls: list[tuple[str, ...]] = []

        def push_with_sandbox_fallback(repo_dir: Path, *args: str):
            proc = real_target_git(repo_dir, *args)
            if args and args[0] == "push":
                push_calls.append(args)
                if proc.returncode != 0 and "NtCreateDirectoryObject" in (proc.stderr or ""):
                    # Windows sandbox blocks MSYS sh.exe used by local-path git push;
                    # transfer objects and update ref in origin.git via git bundle instead.
                    bundle_path = self.root / "push.bundle"
                    self._git(repo_dir, "bundle", "create", str(bundle_path), branch)
                    self._git(self.origin_bare, "bundle", "unbundle", str(bundle_path))
                    sha = self._git(repo_dir, "rev-parse", branch).stdout.strip()
                    self._git(self.origin_bare, "update-ref", f"refs/heads/{branch}", sha)
                    return subprocess.CompletedProcess(args=["git", *args], returncode=0, stdout="", stderr="")
            return proc

        with patch("tools._target_git", side_effect=push_with_sandbox_fallback):
            res = tools.export_workspace_to_branch(
                branch_name=branch,
                commit_message="feat: offline verified export",
                target_repo_dir=self.target_repo,
                push=True,
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["branch"], branch)
        self.assertTrue(res["pushed"])
        self.assertEqual(push_calls, [("push", "-u", "origin", branch)])
        self.assertIsNone(res["pr_url"])

        # Target repo must return to 'main' with a clean working tree
        cur_branch = self._git(self.target_repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
        self.assertEqual(cur_branch, "main")
        self.assertEqual(self._git(self.target_repo, "status", "--porcelain").stdout.strip(), "")

        # Verify source files + governance docs exist on the exported branch
        tree_files = set(
            self._git(self.target_repo, "ls-tree", "-r", "--name-only", branch).stdout.splitlines()
        )
        self.assertIn("app.py", tree_files)
        self.assertIn("pkg/util.py", tree_files)
        self.assertIn(f"docs/juno-export/{branch}/01_requirements.md", tree_files)
        self.assertIn(f"docs/juno-export/{branch}/05_traceability.md", tree_files)
        self.assertIn(f"docs/juno-export/{branch}/06_review.md", tree_files)

        # Verify bare origin.git received the pushed branch at the exact commit SHA
        remote_sha = self._git(
            self.origin_bare, "rev-parse", f"refs/heads/{branch}"
        ).stdout.strip()
        self.assertEqual(remote_sha, res["commit_sha"])

    def test_e_create_pr_with_github_token_mocks_urlopen(self) -> None:
        self._populate_workspace()
        captured: dict[str, object] = {}

        class _FakeResponse:
            def __init__(self, payload: dict[str, object]) -> None:
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def fake_urlopen(req, timeout=15):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["auth"] = req.get_header("Authorization")
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse({"html_url": "https://github.com/acme/sample-repo/pull/123"})

        real_target_git = tools._target_git

        def fake_target_git(repo_dir: Path, *args: str):
            if args == ("remote", "get-url", "origin"):
                return subprocess.CompletedProcess(
                    args=["git", *args],
                    returncode=0,
                    stdout="https://github.com/acme/sample-repo.git\n",
                    stderr="",
                )
            if args and args[0] == "push":
                return subprocess.CompletedProcess(args=["git", *args], returncode=0, stdout="", stderr="")
            return real_target_git(repo_dir, *args)

        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_offline_token"}), patch(
            "tools._target_git", side_effect=fake_target_git
        ), patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = tools.export_workspace_to_branch(
                branch_name="juno/build-pr",
                commit_message="feat: export pr",
                target_repo_dir=self.target_repo,
                create_pr=True,
                pr_title="feat: automated PR",
                base_branch="main",
            )

        self.assertTrue(res["ok"], res)
        self.assertTrue(res["pushed"])
        self.assertEqual(res["pr_url"], "https://github.com/acme/sample-repo/pull/123")
        self.assertEqual(captured["url"], "https://api.github.com/repos/acme/sample-repo/pulls")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["auth"], "Bearer ghp_offline_token")
        self.assertEqual(captured["body"]["title"], "feat: automated PR")
        self.assertEqual(captured["body"]["head"], "juno/build-pr")
        self.assertEqual(captured["body"]["base"], "main")
        self.assertIn("Exported Files", captured["body"]["body"])

    def test_f_api_workspace_export_branch_200_and_400(self) -> None:
        client = TestClient(web_server.app)
        headers = {"X-Juno-Token": web_server.SESSION_TOKEN}

        ok_payload = {
            "ok": True,
            "branch": "juno/build-api",
            "commit_sha": "0123456789abcdef",
            "files_exported": ["app.py"],
            "pushed": True,
            "pr_url": "https://github.com/acme/sample-repo/pull/55",
        }
        with patch("tools.export_workspace_to_branch", return_value=ok_payload) as mock_export:
            resp = client.post(
                "/api/workspace/export-branch",
                headers=headers,
                json={
                    "branch_name": "juno/build-api",
                    "commit_message": "feat: api export",
                    "push": True,
                    "create_pr": True,
                    "pr_title": "API PR",
                    "base_branch": "main",
                    "force": False,
                },
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), ok_payload)
        mock_export.assert_called_once_with(
            branch_name="juno/build-api",
            commit_message="feat: api export",
            push=True,
            create_pr=True,
            pr_title="API PR",
            base_branch="main",
            force=False,
        )

        with patch(
            "tools.export_workspace_to_branch",
            return_value={"ok": False, "error": "Invalid branch name '../evil'."},
        ):
            bad_resp = client.post(
                "/api/workspace/export-branch",
                headers=headers,
                json={"branch_name": "../evil"},
            )
        self.assertEqual(bad_resp.status_code, 400)
        self.assertEqual(bad_resp.json(), {"detail": "Invalid branch name '../evil'."})


if __name__ == "__main__":
    unittest.main()
