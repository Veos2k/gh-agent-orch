"""Offline unit tests for gh-agent-orch."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from gh_agent_orch.agents_md import END_MARKER, START_MARKER, render_agents_md, upsert_agents_md
from gh_agent_orch.config import AppConfig, GlobalConfig, RepoConfig, RoleConfig, VisualConfig, load_config
from gh_agent_orch.db import StateDB
from gh_agent_orch.github import GitHubClient, parse_http_response
from gh_agent_orch.pipeline import Orchestrator, _diff_stats_and_tiny_docs_tests, _load_quality_rubrics
from gh_agent_orch.visual_probe import VisualCapture, VisualProbeReport
from gh_agent_orch.runners import (
    RunnerResult,
    extract_json_object,
    extract_prime_assistant_text,
    run_agy,
    validate_against_schema,
)
from gh_agent_orch.worktree import WorktreeManager, check_protected_paths


class TestConfigAndDB(unittest.TestCase):
    def test_load_repo_config(self) -> None:
        cfg = load_config(Path(__file__).resolve().parent.parent / "config.example.toml")
        self.assertEqual(cfg.globals.poll_interval_s, 15)
        self.assertEqual(cfg.roles["reviewer"].model, "claude-opus-5-6")
        self.assertEqual(cfg.roles["reviewer"].effort, "high")
        self.assertEqual(cfg.roles["explorer"].effort, "max")
        self.assertEqual(cfg.roles["coder"].model, "gemini-pro-orchestrator-neon")
        self.assertEqual(cfg.repos[0].name, "owner/example-repo")
        self.assertEqual(cfg.repos[0].default_branch, "main")
        self.assertIn("AGENTS.md", cfg.repos[0].protected_globs)
        self.assertIn("QUALITY_BAR.md", cfg.repos[0].protected_globs)
        self.assertIn("DESIGN_RUBRIC.md", cfg.repos[0].protected_globs)
        self.assertIn("visual_critic", cfg.roles)

    def test_db_migration_adds_visual_columns(self) -> None:
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE prs (
                    repo TEXT NOT NULL, number INTEGER NOT NULL, head_sha TEXT NOT NULL,
                    branch TEXT, issue_number INTEGER, fix_round INTEGER NOT NULL DEFAULT 0,
                    ci_status TEXT, review_status TEXT, review_json TEXT,
                    adv_status TEXT, adv_json TEXT, qa_status TEXT, qa_json TEXT,
                    merge_status TEXT, state TEXT NOT NULL DEFAULT 'open',
                    last_error TEXT, updated_at REAL NOT NULL,
                    PRIMARY KEY (repo, number)
                )
                """
            )
            conn.commit()
            conn.close()
            db = StateDB(db_path)
            try:
                db.ensure_pr_for_sha("o/r", 1, "sha1")
                db.update_pr("o/r", 1, visual_status="PASS", visual_json={"verdict": "PASS"})
                row = db.get_pr("o/r", 1)
                assert row is not None
                self.assertEqual(row["visual_status"], "PASS")
                moved = db.ensure_pr_for_sha("o/r", 1, "sha2")
                self.assertIsNone(moved["visual_status"])
                self.assertIsNone(moved["visual_json"])
            finally:
                db.close()

    def test_load_quality_rubrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(_load_quality_rubrics(root), "")
            (root / "QUALITY_BAR.md").write_text("Must have deterministic tests.", encoding="utf-8")
            (root / "DESIGN_RUBRIC.md").write_text("No horizontal overflow.", encoding="utf-8")
            combined = _load_quality_rubrics(root)
            self.assertIn("QUALITY_BAR.md", combined)
            self.assertIn("Must have deterministic tests.", combined)
            self.assertIn("DESIGN_RUBRIC.md", combined)
            self.assertIn("No horizontal overflow.", combined)

    def test_upsert_agents_md_create_update_append(self) -> None:
        base_dir = Path(__file__).resolve().parent.parent
        repo_cfg = RepoConfig("o/r", base_dir, default_branch="main", test_command="pytest -q")
        block = render_agents_md(base_dir, repo_cfg)
        self.assertIn(START_MARKER, block)
        self.assertIn(END_MARKER, block)
        self.assertIn("pytest -q", block)
        self.assertIn("`main`", block)
        self.assertIn("stage:rejected", block)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1. Fresh create
            path, changed = upsert_agents_md(tdir, block)
            self.assertTrue(changed)
            self.assertEqual(path.read_text(encoding="utf-8"), block)
            # 2. Idempotent no-op
            _, changed2 = upsert_agents_md(tdir, block)
            self.assertFalse(changed2)
            # 3. Marker replacement preserves surrounding content
            path.write_text(f"# Custom Intro\n\n{START_MARKER}\nold\n{END_MARKER}\n\n# Footer\n", encoding="utf-8")
            _, changed3 = upsert_agents_md(tdir, block)
            self.assertTrue(changed3)
            txt3 = path.read_text(encoding="utf-8")
            self.assertIn("# Custom Intro", txt3)
            self.assertIn("# Footer", txt3)
            self.assertNotIn("\nold\n", txt3)
            self.assertIn("pytest -q", txt3)
            # 4. Append when existing AGENTS.md lacks markers
            path.write_text("# Existing Repo Rules\nKeep code tidy.\n", encoding="utf-8")
            _, changed4 = upsert_agents_md(tdir, block)
            self.assertTrue(changed4)
            txt4 = path.read_text(encoding="utf-8")
            self.assertTrue(txt4.startswith("# Existing Repo Rules\nKeep code tidy.\n\n"))
            self.assertIn(START_MARKER, txt4)
            self.assertIn(END_MARKER, txt4)

    def test_db_sha_invalidation_preserves_fix_round(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.db")
            try:
                db.ensure_pr_for_sha("o/r", 2, "sha1", branch="feat/a", issue_number=1)
                db.update_pr(
                    "o/r", 2,
                    ci_status="success",
                    review_status="APPROVE",
                    adv_status="PASS",
                    qa_status="PASS",
                    merge_status="merged",
                )
                self.assertEqual(db.increment_pr_fix_round("o/r", 2), 1)
                # Same SHA keeps statuses
                same = db.ensure_pr_for_sha("o/r", 2, "sha1")
                self.assertEqual(same["review_status"], "APPROVE")
                self.assertEqual(same["fix_round"], 1)
                # New SHA resets all gate verdicts while preserving fix_round
                moved = db.ensure_pr_for_sha("o/r", 2, "sha2")
                self.assertIsNone(moved["ci_status"])
                self.assertIsNone(moved["review_status"])
                self.assertIsNone(moved["adv_status"])
                self.assertIsNone(moved["qa_status"])
                self.assertIsNone(moved["merge_status"])
                self.assertEqual(moved["fix_round"], 1)
                self.assertEqual(moved["state"], "open")
            finally:
                db.close()


class TestGitHubETag(unittest.TestCase):
    def test_parse_http_and_304_cache_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.db")
            gh = GitHubClient(db)
            raw_200 = 'HTTP/2.0 200 OK\r\nETag: W/"abc123"\r\nContent-Type: application/json\r\n\r\n[{"number": 1}]'
            raw_304 = "HTTP/2.0 304 Not Modified\r\nETag: W/\"abc123\"\r\n\r\n"
            status, headers, body = parse_http_response(raw_200)
            self.assertEqual(status, 200)
            self.assertEqual(headers["etag"], 'W/"abc123"')
            self.assertEqual(body, '[{"number": 1}]')

            with patch.object(
                gh,
                "_run",
                side_effect=[
                    subprocess.CompletedProcess(["gh"], 0, stdout=raw_200, stderr=""),
                    subprocess.CompletedProcess(["gh"], 1, stdout=raw_304, stderr="gh: 304"),
                ],
            ):
                data1, nm1 = gh.api_get_cached("repos/o/r/issues")
                self.assertFalse(nm1)
                self.assertEqual(data1, [{"number": 1}])
                data2, nm2 = gh.api_get_cached("repos/o/r/issues")
                self.assertTrue(nm2)
                self.assertEqual(data2, [{"number": 1}])
            db.close()

    def test_list_todo_issues_filters_out_prs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.db")
            gh = GitHubClient(db)
            with patch.object(
                gh,
                "api_get_cached",
                return_value=(
                    [
                        {"number": 1, "title": "real issue"},
                        {"number": 2, "title": "a pr", "pull_request": {"url": "..."}},
                    ],
                    False,
                ),
            ):
                issues, _ = gh.list_todo_issues("o/r")
                self.assertEqual([i["number"] for i in issues], [1])
            db.close()


class TestRunnersParsing(unittest.TestCase):
    def test_prime_ndjson_extraction(self) -> None:
        ndjson = "\n".join(
            [
                json.dumps({"type": "agent_start"}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": '{"verdict":"APPROVE"}'}],
                            "usage": {"totalTokens": 123},
                            "stopReason": "stop",
                        },
                    }
                ),
            ]
        )
        text, usage = extract_prime_assistant_text(ndjson)
        self.assertEqual(text, '{"verdict":"APPROVE"}')
        self.assertEqual(usage["totalTokens"], 123)

    def test_extract_json_and_validate(self) -> None:
        raw = "Here you go:\n```json\n{\"verdict\": \"APPROVE\", \"count\": 0}\n```"
        obj = extract_json_object(raw)
        self.assertEqual(obj, {"verdict": "APPROVE", "count": 0})
        schema = {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "verdict": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES"]},
                "count": {"type": "integer"},
            },
            "required": ["verdict", "count"],
        }
        self.assertEqual(validate_against_schema(obj, schema), [])
        bad = {"verdict": "MAYBE", "count": "0", "extra": True}
        errs = validate_against_schema(bad, schema)
        self.assertGreaterEqual(len(errs), 3)
        # Concatenated/repeated top-level JSON objects with nested dicts (observed in agy output)
        repeated = '{"verdict":"PASS","items":[{"id":"AC1"}]}\n{"verdict":"PASS","items":[{"id":"AC1"}]}\n'
        self.assertEqual(extract_json_object(repeated), {"verdict": "PASS", "items": [{"id": "AC1"}]})

    def test_tiny_docs_or_tests_classifier(self) -> None:
        pr_tiny = {"files": [{"path": "README.md"}, {"path": "tests/test_a.py"}]}
        self.assertTrue(_diff_stats_and_tiny_docs_tests(pr_tiny, "+a\n-b\n+c\n", 40))
        pr_code = {"files": [{"path": "src/utils.py"}]}
        self.assertFalse(_diff_stats_and_tiny_docs_tests(pr_code, "+a\n", 40))

    def test_run_agy_retries_once_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            role = RoleConfig("coder", "agy", "gemini-pro-orchestrator-neon", timeout_s=60)
            ok_stdout = json.dumps({"status": "SUCCESS", "response": "done", "duration_seconds": 1.2, "usage": {}})
            with patch(
                "gh_agent_orch.runners.subprocess.run",
                side_effect=[
                    subprocess.TimeoutExpired(cmd=["agy"], timeout=120),
                    subprocess.CompletedProcess(["agy"], 0, stdout=ok_stdout, stderr=""),
                ],
            ) as mock_run:
                res = run_agy(
                    role,
                    cwd=tmp_p,
                    task_prompt="fix it",
                    state_dir=tmp_p / "state",
                    repo_slug="o__r",
                    item_label="pr-1",
                )
                self.assertTrue(res.ok)
                self.assertEqual(res.text, "done")
                self.assertEqual(mock_run.call_count, 2)
                log_text = res.log_path.read_text(encoding="utf-8")
                self.assertIn("ATTEMPT 1/2 TIMEOUT", log_text)
                self.assertIn("ATTEMPT 2/2", log_text)


class TestWorktreeAndProtectedPaths(unittest.TestCase):
    def _init_git_repo(self, root: Path) -> None:
        def g(*args: str) -> None:
            subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True)

        g("init", "-b", "master")
        g("config", "user.email", "t@example.com")
        g("config", "user.name", "Tester")
        (root / "tests").mkdir()
        (root / "tests/test_ok.py").write_text("assert True\n")
        (root / ".github/workflows").mkdir(parents=True)
        (root / ".github/workflows/ci.yml").write_text("name: ci\n")
        (root / "app.py").write_text("x = 1\n")
        g("add", "-A")
        g("commit", "-m", "init")

    def test_symlink_safe_teardown_and_protected_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            repo.mkdir()
            self._init_git_repo(repo)
            # External large dir simulated inside repo (gitignored like vendor_assets/)
            (repo / ".gitignore").write_text("/vendor_assets/\n")
            vendor = repo / "vendor_assets"
            vendor.mkdir()
            sentinel = vendor / "keep.txt"
            sentinel.write_text("DO_NOT_DELETE")
            subprocess.run(["git", "add", ".gitignore"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "ignore vendor_assets"], cwd=str(repo), check=True, capture_output=True)

            wtm = WorktreeManager(tmp_p / "state")
            rcfg = RepoConfig(
                name="o/r",
                local_path=repo,
                default_branch="master",
                worktree_symlinks=("vendor_assets",),
            )
            with wtm.checkout(rcfg, "job1", "HEAD", branch="feat/test", fetch_first=False) as wt:
                self.assertTrue((wt / "vendor_assets").is_symlink())
                self.assertEqual((wt / "vendor_assets/keep.txt").read_text(), "DO_NOT_DELETE")
                # Case 1: adding a new test file is ALLOWED
                (wt / "tests/test_new.py").write_text("assert 1 == 1\n")
                subprocess.run(["git", "add", "-A"], cwd=str(wt), check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "add test"], cwd=str(wt), check=True, capture_output=True)
                self.assertEqual(
                    check_protected_paths(wt, "master", "HEAD", rcfg.protected_globs),
                    [],
                )
                # Case 2: modifying workflow, AGENTS.md, & deleting test file is BLOCKED
                (wt / ".github/workflows/ci.yml").write_text("name: evil\n")
                (wt / "AGENTS.md").write_text("# hijacked\n")
                (wt / "tests/test_ok.py").unlink()
                subprocess.run(["git", "add", "-A"], cwd=str(wt), check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "bad"], cwd=str(wt), check=True, capture_output=True)
                violations = check_protected_paths(wt, "master", "HEAD", rcfg.protected_globs)
                self.assertEqual(len(violations), 3)
                # Case 3: allow_meta bypasses
                self.assertEqual(
                    check_protected_paths(wt, "master", "HEAD", rcfg.protected_globs, allow_meta=True),
                    [],
                )

            # Target directory MUST still exist untouched after worktree teardown!
            self.assertTrue(sentinel.exists())
            self.assertEqual(sentinel.read_text(), "DO_NOT_DELETE")


class _FakeGH:
    def __init__(self, pr_state: dict) -> None:
        self.pr_state = pr_state
        self.comments: list[tuple[str, int, str]] = []
        self.statuses: list[tuple[str, str, str]] = []
        self.labels_history: list[tuple[int, list[str] | None, list[str] | None]] = []
        self.created_issues: list[tuple[str, str, list[str]]] = []
        self.closed_prs: list[tuple[int, str | None]] = []
        self.merged = False

    def get_pr(self, repo: str, num: int) -> dict:
        return dict(self.pr_state)

    def get_issue(self, repo: str, num: int) -> dict:
        return {"number": num, "title": "Fix thing", "body": "AC1: works", "state": "OPEN", "labels": []}

    def get_pr_diff(self, repo: str, num: int) -> str:
        return "diff --git a/app.py b/app.py\n+x = 2\n"

    def set_commit_status(self, repo: str, sha: str, ctx: str, state: str, desc: str) -> None:
        self.statuses.append((ctx, state, sha))

    def comment_pr(self, repo: str, num: int, body: str) -> None:
        self.comments.append(("pr", num, body))

    def edit_pr_labels(self, repo: str, num: int, *, add=None, remove=None) -> None:
        self.labels_history.append((num, add, remove))

    def merge_pr_squash(self, repo: str, num: int, subject: str, body: str = "") -> str:
        self.merged = True
        self.pr_state["state"] = "MERGED"
        return "ok"

    def close_pr(self, repo: str, num: int, *, comment: str | None = None) -> None:
        self.pr_state["state"] = "CLOSED"
        self.closed_prs.append((num, comment))

    def create_issue(self, repo: str, title: str, body: str, labels: list[str]) -> dict:
        self.created_issues.append((title, body, list(labels)))
        return {"number": 100 + len(self.created_issues), "url": f"https://github.com/{repo}/issues/{100 + len(self.created_issues)}"}


class _FakeWTM:
    def __init__(self, wt_path: Path) -> None:
        self.wt_path = wt_path

    def fetch(self, repo_cfg: RepoConfig, *, prune: bool = True) -> None:
        return None

    def checkout(self, repo_cfg: RepoConfig, job_id: str, ref: str, *, branch=None, fetch_first=True):
        from contextlib import nullcontext
        return nullcontext(self.wt_path)

    def git(self, cwd: Path, args: list[str], *, check: bool = True, timeout: int = 120):
        if args[0] == "status":
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(args, 0, stdout="sha-fixed\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def sync_local_checkout(self, repo_cfg: RepoConfig):
        return True, "fast-forwarded"


class TestPipelineTransitions(unittest.TestCase):
    def _make_cfg(self, tmp: Path) -> AppConfig:
        return AppConfig(
            base_dir=tmp,
            globals=GlobalConfig(state_dir=tmp / "state", max_fix_rounds=2),
            roles={
                "explorer": RoleConfig("explorer", "prime-agent", "local", effort="max"),
                "coder": RoleConfig("coder", "agy", "gemini-pro-orchestrator-neon"),
                "reviewer": RoleConfig("reviewer", "prime-agent", "claude-opus-5-6", effort="high"),
                "adversarial_tester": RoleConfig("adversarial_tester", "prime-agent", "local", effort="max"),
                "qa_verifier": RoleConfig("qa_verifier", "agy", "gemini-4-neon-xhigh"),
            },
            repos=[RepoConfig("o/r", tmp, default_branch="master", test_command="")],
        )

    def test_review_reject_then_fix_then_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg = self._make_cfg(tmp_p)
            db = StateDB(cfg.globals.state_dir / "state.db")
            pr = {
                "number": 2,
                "title": "Add rate norm",
                "body": "Closes #1",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "agent/issue-1-rate",
                "headRefOid": "sha-1",
                "labels": [],
                "files": [{"path": "src/utils.py"}],
            }
            gh = _FakeGH(pr)
            wtm = _FakeWTM(tmp_p)
            orch = Orchestrator(cfg, db=db, gh=gh, worktrees=wtm)
            review_calls = {"n": 0}

            def fake_run_role(role_name: str, **kwargs) -> RunnerResult:
                if role_name == "reviewer":
                    review_calls["n"] += 1
                    if review_calls["n"] == 1:
                        return RunnerResult(
                            True, "", {
                                "verdict": "REQUEST_CHANGES",
                                "risk_level": "medium",
                                "summary": "Bug on singular",
                                "blocking_issues": [
                                    {
                                        "severity": "MEDIUM",
                                        "file": "app.py",
                                        "line": 1,
                                        "title": "Plural bug",
                                        "evidence": "1 -> bytes",
                                        "suggested_fix": "use singular",
                                    }
                                ],
                                "non_blocking_notes": [],
                            }, {}, 1.0, tmp_p / "r.log"
                        )
                    return RunnerResult(
                        True, "", {
                            "verdict": "APPROVE",
                            "risk_level": "low",
                            "summary": "Clean",
                            "blocking_issues": [],
                            "non_blocking_notes": [],
                        }, {}, 1.0, tmp_p / "r.log"
                    )
                if role_name == "adversarial_tester":
                    return RunnerResult(
                        True, "", {
                            "status": "PASS",
                            "summary": "All probes passed",
                            "baseline_command": "",
                            "baseline_passed": True,
                            "probes_run": [],
                            "confirmed_defects": [],
                            "coverage_gaps": [],
                        }, {}, 1.0, tmp_p / "a.log"
                    )
                if role_name == "coder":
                    pr["headRefOid"] = "sha-fixed"
                    return RunnerResult(True, "fixed", None, {}, 1.0, tmp_p / "c.log")
                if role_name == "qa_verifier":
                    return RunnerResult(
                        True, "", {
                            "verdict": "PASS",
                            "risk_level": "low",
                            "summary": "Verified",
                            "ac_matrix": [{"id": "AC1", "criterion": "works", "status": "PASS", "evidence": "test"}],
                            "required_fixes": [],
                            "notes": [],
                        }, {}, 1.0, tmp_p / "q.log"
                    )
                raise AssertionError(role_name)

            with patch("gh_agent_orch.pipeline._run_deterministic_ci", return_value=(True, "OK")), patch(
                "gh_agent_orch.pipeline.check_protected_paths", return_value=[]
            ), patch.object(
                orch, "_run_role", side_effect=fake_run_role
            ):
                orch.process_pr(cfg.repos[0], 2)

            self.assertTrue(gh.merged)
            self.assertEqual(review_calls["n"], 2)
            row = db.get_pr("o/r", 2)
            assert row is not None
            self.assertEqual(row["state"], "merged")
            self.assertEqual(row["fix_round"], 1)
            orch.shutdown()
            db.close()

    def test_max_fix_rounds_blocks_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg = self._make_cfg(tmp_p)
            db = StateDB(cfg.globals.state_dir / "state.db")
            pr = {
                "number": 3,
                "title": "Broken PR",
                "body": "Closes #1",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "agent/issue-1-bad",
                "headRefOid": "sha-bad",
                "labels": [],
                "files": [{"path": "app.py"}],
            }
            gh = _FakeGH(pr)
            wtm = _FakeWTM(tmp_p)
            orch = Orchestrator(cfg, db=db, gh=gh, worktrees=wtm)
            counter = {"n": 0}

            def fake_run_role(role_name: str, **kwargs) -> RunnerResult:
                counter["n"] += 1
                pr["headRefOid"] = f"sha-bad-{counter['n']}"
                return RunnerResult(True, "tried", None, {}, 0.5, tmp_p / "c.log")

            with patch("gh_agent_orch.pipeline._run_deterministic_ci", return_value=(False, "still red")), patch(
                "gh_agent_orch.pipeline.check_protected_paths", return_value=[]
            ), patch.object(
                orch, "_run_role", side_effect=fake_run_role
            ):
                orch.process_pr(cfg.repos[0], 3)

            self.assertFalse(gh.merged)
            row = db.get_pr("o/r", 3)
            assert row is not None
            self.assertEqual(row["state"], "blocked")
            self.assertTrue(any(add == ["stage:blocked"] for _, add, _ in gh.labels_history))
            orch.shutdown()
            db.close()

    def test_non_critical_adv_finding_goes_to_qa_verifier(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg = self._make_cfg(tmp_p)
            db = StateDB(cfg.globals.state_dir / "state.db")
            pr = {
                "number": 4,
                "title": "Clean PR with adv HIGH quirk",
                "body": "Closes #1",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "agent/issue-1-ok",
                "headRefOid": "sha-ok",
                "labels": [],
                "files": [{"path": "app.py"}],
            }
            gh = _FakeGH(pr)
            wtm = _FakeWTM(tmp_p)
            orch = Orchestrator(cfg, db=db, gh=gh, worktrees=wtm)
            called_roles: list[str] = []

            def fake_run_role(role_name: str, **kwargs) -> RunnerResult:
                called_roles.append(role_name)
                if role_name == "reviewer":
                    return RunnerResult(
                        True, "", {
                            "verdict": "APPROVE",
                            "risk_level": "low",
                            "summary": "Approved",
                            "blocking_issues": [],
                            "non_blocking_notes": [],
                        }, {}, 1.0, tmp_p / "r.log"
                    )
                if role_name == "adversarial_tester":
                    return RunnerResult(
                        True, "", {
                            "status": "DEFECTS_FOUND",
                            "summary": "Non-critical edge quirk",
                            "baseline_command": "",
                            "baseline_passed": True,
                            "probes_run": [],
                            "confirmed_defects": [
                                {
                                    "severity": "HIGH",
                                    "title": "Edge quirk",
                                    "file": "app.py",
                                    "reproduction": "edge()",
                                    "expected": "a",
                                    "actual": "b",
                                }
                            ],
                            "coverage_gaps": [],
                        }, {}, 1.0, tmp_p / "a.log"
                    )
                if role_name == "qa_verifier":
                    return RunnerResult(
                        True, "", {
                            "verdict": "PASS",
                            "risk_level": "low",
                            "summary": "Adjudicated as pre-existing quirk",
                            "ac_matrix": [{"id": "AC1", "criterion": "works", "status": "PASS", "evidence": "test"}],
                            "required_fixes": [],
                            "notes": ["Pre-existing quirk noted"],
                        }, {}, 1.0, tmp_p / "q.log"
                    )
                raise AssertionError(f"Unexpected role {role_name}")

            with patch("gh_agent_orch.pipeline._run_deterministic_ci", return_value=(True, "OK")), patch(
                "gh_agent_orch.pipeline.check_protected_paths", return_value=[]
            ), patch.object(
                orch, "_run_role", side_effect=fake_run_role
            ):
                orch.process_pr(cfg.repos[0], 4)

            self.assertIn("qa_verifier", called_roles)
            self.assertNotIn("coder", called_roles)
            self.assertTrue(gh.merged)
            orch.shutdown()
            db.close()

    def test_reviewer_reject_closes_pr_without_fix_round(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg = self._make_cfg(tmp_p)
            db = StateDB(cfg.globals.state_dir / "state.db")
            pr = {
                "number": 5,
                "title": "Unrequested rewrite",
                "body": "",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "feat/rewrite",
                "headRefOid": "sha-rw",
                "labels": [],
                "files": [{"path": "app.py"}],
            }
            gh = _FakeGH(pr)
            wtm = _FakeWTM(tmp_p)
            orch = Orchestrator(cfg, db=db, gh=gh, worktrees=wtm)
            called_roles: list[str] = []

            def fake_run_role(role_name: str, **kwargs) -> RunnerResult:
                called_roles.append(role_name)
                if role_name == "reviewer":
                    return RunnerResult(
                        True, "", {
                            "verdict": "REJECT",
                            "risk_level": "high",
                            "summary": "Mixes unrelated rewrite with bug fix.",
                            "reject_reason": "SPLIT_REQUIRED: split formatting rewrite from bug fix",
                            "blocking_issues": [],
                            "follow_up_issues": [],
                            "non_blocking_notes": [],
                        }, {}, 1.0, tmp_p / "r.log"
                    )
                if role_name == "adversarial_tester":
                    return RunnerResult(
                        True, "", {
                            "status": "PASS",
                            "summary": "ok",
                            "baseline_command": "",
                            "baseline_passed": True,
                            "probes_run": [],
                            "confirmed_defects": [],
                            "coverage_gaps": [],
                        }, {}, 1.0, tmp_p / "a.log"
                    )
                raise AssertionError(f"Unexpected role {role_name}")

            with patch("gh_agent_orch.pipeline._run_deterministic_ci", return_value=(True, "OK")), patch(
                "gh_agent_orch.pipeline.check_protected_paths", return_value=[]
            ), patch.object(orch, "_run_role", side_effect=fake_run_role):
                orch.process_pr(cfg.repos[0], 5)

            self.assertFalse(gh.merged)
            self.assertEqual(len(gh.closed_prs), 1)
            self.assertIn("SPLIT_REQUIRED", gh.closed_prs[0][1] or "")
            self.assertNotIn("coder", called_roles)
            self.assertTrue(any(add == ["stage:rejected"] for _, add, _ in gh.labels_history))
            row = db.get_pr("o/r", 5)
            assert row is not None
            self.assertEqual(row["state"], "rejected")
            orch.shutdown()
            db.close()

    def test_accept_with_followups_merges_and_creates_backlog_issues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg = self._make_cfg(tmp_p)
            db = StateDB(cfg.globals.state_dir / "state.db")
            pr = {
                "number": 6,
                "title": "Add helper",
                "body": "Closes #1",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "feat/helper",
                "headRefOid": "sha-h",
                "labels": [],
                "files": [{"path": "app.py"}],
            }
            gh = _FakeGH(pr)
            wtm = _FakeWTM(tmp_p)
            orch = Orchestrator(cfg, db=db, gh=gh, worktrees=wtm)

            def fake_run_role(role_name: str, **kwargs) -> RunnerResult:
                if role_name == "reviewer":
                    return RunnerResult(
                        True, "", {
                            "verdict": "ACCEPT_WITH_FOLLOWUPS",
                            "risk_level": "low",
                            "summary": "Good, minor follow-up.",
                            "blocking_issues": [],
                            "follow_up_issues": [
                                {"title": "Extract duplicate parser", "body": "Reuse parse_x()", "severity": "LOW"}
                            ],
                            "non_blocking_notes": [],
                        }, {}, 1.0, tmp_p / "r.log"
                    )
                if role_name == "adversarial_tester":
                    return RunnerResult(
                        True, "", {
                            "status": "PASS",
                            "summary": "ok",
                            "baseline_command": "",
                            "baseline_passed": True,
                            "probes_run": [],
                            "confirmed_defects": [],
                            "coverage_gaps": [],
                        }, {}, 1.0, tmp_p / "a.log"
                    )
                if role_name == "qa_verifier":
                    return RunnerResult(
                        True, "", {
                            "verdict": "ACCEPT_WITH_FOLLOWUPS",
                            "risk_level": "low",
                            "summary": "Verified with one duplicate note.",
                            "ac_matrix": [{"id": "AC1", "criterion": "works", "status": "PASS", "evidence": "test"}],
                            "required_fixes": [],
                            "follow_up_issues": [
                                {"title": "Extract duplicate parser", "body": "Dup", "severity": "LOW"},
                                {"title": "Add property test", "body": "Optional fuzz", "severity": "LOW"},
                            ],
                            "notes": [],
                        }, {}, 1.0, tmp_p / "q.log"
                    )
                raise AssertionError(role_name)

            with patch("gh_agent_orch.pipeline._run_deterministic_ci", return_value=(True, "OK")), patch(
                "gh_agent_orch.pipeline.check_protected_paths", return_value=[]
            ), patch.object(orch, "_run_role", side_effect=fake_run_role):
                orch.process_pr(cfg.repos[0], 6)

            self.assertTrue(gh.merged)
            # Deduplicated across reviewer + qa_verifier -> 2 unique issues labeled backlog
            self.assertEqual([t for t, _, _ in gh.created_issues], ["Extract duplicate parser", "Add property test"])
            self.assertTrue(all(lbls == ["backlog"] for _, _, lbls in gh.created_issues))
            orch.shutdown()
            db.close()

    def test_visual_critic_skips_non_ui_and_blocks_then_passes_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg = AppConfig(
                base_dir=tmp_p,
                globals=GlobalConfig(state_dir=tmp_p / "state", max_fix_rounds=2),
                roles={
                    "explorer": RoleConfig("explorer", "prime-agent", "local", effort="max"),
                    "coder": RoleConfig("coder", "agy", "gemini-pro-orchestrator-neon"),
                    "reviewer": RoleConfig("reviewer", "prime-agent", "claude-opus-5-6", effort="high"),
                    "adversarial_tester": RoleConfig("adversarial_tester", "prime-agent", "local", effort="max"),
                    "qa_verifier": RoleConfig("qa_verifier", "agy", "gemini-4-neon-xhigh"),
                    "visual_critic": RoleConfig("visual_critic", "agy", "gemini-4-neon-xhigh"),
                },
                repos=[
                    RepoConfig(
                        "o/r",
                        tmp_p,
                        default_branch="master",
                        visual=VisualConfig(enabled=True, compare_base=False),
                    )
                ],
            )
            db = StateDB(cfg.globals.state_dir / "state.db")

            # Case 1: non-UI PR skips visual_critic
            pr_py = {
                "number": 7,
                "title": "Backend tweak",
                "body": "",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "feat/py",
                "headRefOid": "sha-py",
                "labels": [],
                "files": [{"path": "backend/util.py"}],
            }
            gh1 = _FakeGH(pr_py)
            orch = Orchestrator(cfg, db=db, gh=gh1, worktrees=_FakeWTM(tmp_p))
            seen1: list[str] = []

            def run_non_ui(role_name: str, **kwargs) -> RunnerResult:
                seen1.append(role_name)
                if role_name == "reviewer":
                    return RunnerResult(True, "", {"verdict": "APPROVE", "risk_level": "low", "summary": "ok", "blocking_issues": [], "follow_up_issues": [], "non_blocking_notes": []}, {}, 0.1, tmp_p / "r.log")
                if role_name == "adversarial_tester":
                    return RunnerResult(True, "", {"status": "PASS", "summary": "ok", "baseline_command": "", "baseline_passed": True, "probes_run": [], "confirmed_defects": [], "coverage_gaps": []}, {}, 0.1, tmp_p / "a.log")
                if role_name == "qa_verifier":
                    return RunnerResult(True, "", {"verdict": "PASS", "risk_level": "low", "summary": "ok", "ac_matrix": [], "required_fixes": [], "follow_up_issues": [], "notes": []}, {}, 0.1, tmp_p / "q.log")
                raise AssertionError(f"Unexpected {role_name}")

            with patch("gh_agent_orch.pipeline._run_deterministic_ci", return_value=(True, "OK")), patch(
                "gh_agent_orch.pipeline.check_protected_paths", return_value=[]
            ), patch.object(orch, "_run_role", side_effect=run_non_ui):
                orch.process_pr(cfg.repos[0], 7)

            self.assertTrue(gh1.merged)
            self.assertNotIn("visual_critic", seen1)
            row7 = db.get_pr("o/r", 7)
            assert row7 is not None
            self.assertEqual(row7["visual_status"], "SKIPPED")

            # Case 2: UI PR triggers visual_critic -> REQUEST_CHANGES -> coder fix -> PASS -> merge
            pr_ui = {
                "number": 8,
                "title": "Add toolbar",
                "body": "",
                "state": "OPEN",
                "isDraft": False,
                "headRefName": "feat/ui",
                "headRefOid": "sha-ui-1",
                "labels": [],
                "files": [{"path": "web/index.html"}],
            }
            gh2 = _FakeGH(pr_ui)
            orch2 = Orchestrator(cfg, db=db, gh=gh2, worktrees=_FakeWTM(tmp_p))
            vis_calls = {"n": 0}
            fake_png = tmp_p / "after.png"
            fake_png.write_bytes(b"\x89PNG\r\n\x1a\n")
            fake_report = VisualProbeReport(
                ok=True,
                browser_bin="fake-chrome",
                captures=[VisualCapture("after", "/", "1280x800", str(fake_png), {"horizontal_overflow": None})],
            )

            def run_ui(role_name: str, **kwargs) -> RunnerResult:
                if role_name == "reviewer":
                    return RunnerResult(True, "", {"verdict": "APPROVE", "risk_level": "low", "summary": "ok", "blocking_issues": [], "follow_up_issues": [], "non_blocking_notes": []}, {}, 0.1, tmp_p / "r.log")
                if role_name == "adversarial_tester":
                    return RunnerResult(True, "", {"status": "PASS", "summary": "ok", "baseline_command": "", "baseline_passed": True, "probes_run": [], "confirmed_defects": [], "coverage_gaps": []}, {}, 0.1, tmp_p / "a.log")
                if role_name == "qa_verifier":
                    return RunnerResult(True, "", {"verdict": "PASS", "risk_level": "low", "summary": "ok", "ac_matrix": [], "required_fixes": [], "follow_up_issues": [], "notes": []}, {}, 0.1, tmp_p / "q.log")
                if role_name == "visual_critic":
                    vis_calls["n"] += 1
                    self.assertTrue(kwargs.get("extra_dirs"))
                    self.assertEqual(kwargs.get("attachments"), [fake_png])
                    if vis_calls["n"] == 1:
                        return RunnerResult(
                            True, "", {
                                "verdict": "REQUEST_CHANGES",
                                "summary": "Buttons overlap",
                                "issues": [
                                    {
                                        "severity": "HIGH",
                                        "route": "/",
                                        "viewport": "1280x800",
                                        "category": "overlap",
                                        "element": "#save",
                                        "evidence": "overlaps #cancel",
                                        "suggested_fix": "add gap: 8px",
                                    }
                                ],
                                "follow_up_issues": [],
                                "notes": [],
                            }, {}, 0.5, tmp_p / "v.log"
                        )
                    return RunnerResult(
                        True, "", {
                            "verdict": "PASS",
                            "summary": "Clean layout",
                            "issues": [],
                            "follow_up_issues": [],
                            "notes": [],
                        }, {}, 0.5, tmp_p / "v.log"
                    )
                if role_name == "coder":
                    pr_ui["headRefOid"] = "sha-ui-2"
                    return RunnerResult(True, "fixed ui", None, {}, 0.2, tmp_p / "c.log")
                raise AssertionError(role_name)

            with patch("gh_agent_orch.pipeline._run_deterministic_ci", return_value=(True, "OK")), patch(
                "gh_agent_orch.pipeline.check_protected_paths", return_value=[]
            ), patch(
                "gh_agent_orch.pipeline.run_visual_probe", return_value=fake_report
            ), patch.object(orch2, "_run_role", side_effect=run_ui):
                orch2.process_pr(cfg.repos[0], 8)

            self.assertTrue(gh2.merged)
            self.assertEqual(vis_calls["n"], 2)
            row8 = db.get_pr("o/r", 8)
            assert row8 is not None
            self.assertEqual(row8["visual_status"], "PASS")
            self.assertEqual(row8["fix_round"], 1)
            orch.shutdown()
            orch2.shutdown()
            db.close()


if __name__ == "__main__":
    unittest.main()
