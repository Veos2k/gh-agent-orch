"""Command-line interface for gh-agent-orch."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import logging
from pathlib import Path
import sys

from .agents_md import render_agents_md, upsert_agents_md
from .config import DEFAULT_CONFIG_PATH, load_config
from .daemon import poke_daemon, run_daemon
from .db import StateDB
from .github import GitHubClient
from .pipeline import Orchestrator
from .worktree import WorktreeManager


def _setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gh-agent-orch", description="Zero-human-in-the-loop multi-agent GitHub orchestrator")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.toml")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("daemon", help="Run the polling + poke daemon")

    p_once = sub.add_parser("run-once", help="Run one synchronous poll/dispatch cycle")
    p_once.add_argument("--repo", default=None, help="Limit to a single owner/repo")

    sub.add_parser("poke", help="Wake a running daemon immediately via Unix socket")

    p_status = sub.add_parser("status", help="Show SQLite state snapshot")
    p_status.add_argument("--json", action="store_true", dest="as_json", help="Emit raw JSON")

    p_init = sub.add_parser("init-labels", help="Ensure workflow labels exist on configured repo(s)")
    p_init.add_argument("--repo", default=None, help="Limit to a single owner/repo")

    p_agents = sub.add_parser("init-agents-md", help="Create or update standard GitHub AGENTS.md for a managed repo")
    p_agents.add_argument("--repo", required=True, help="Target owner/repo")
    p_agents.add_argument("--pr", action="store_true", help="Commit to a feature branch, push, and open a PR on GitHub")
    p_agents.add_argument("--no-poke", action="store_true", help="Do not poke the daemon after opening a PR")

    p_issue = sub.add_parser("issue", help="File a GitHub issue labeled agent:todo and poke daemon")
    p_issue.add_argument("--repo", required=True, help="Target owner/repo")
    p_issue.add_argument("--title", required=True, help="Issue title")
    p_issue.add_argument("--body", default=None, help="Issue body text")
    p_issue.add_argument("--body-file", default=None, help="Read issue body from file")
    p_issue.add_argument("--label", action="append", default=[], help="Extra label(s)")
    p_issue.add_argument("--no-poke", action="store_true", help="Do not poke the daemon")

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    cfg = load_config(args.config)

    if args.cmd == "daemon":
        run_daemon(cfg)
        return 0

    if args.cmd == "poke":
        ok = poke_daemon(cfg.globals.state_dir)
        print("poked" if ok else "daemon not reachable (no poke.sock)")
        return 0 if ok else 1

    if args.cmd == "status":
        db = StateDB(cfg.globals.state_dir / "state.db")
        try:
            snap = db.snapshot()
        finally:
            db.close()
        if args.as_json:
            print(json.dumps(snap, indent=2))
            return 0
        print(f"=== ISSUES ({len(snap['issues'])}) ===")
        for it in snap["issues"]:
            print(f"  {it['repo']}#{it['number']} state={it['state']} pr={it['pr_number']} branch={it['branch']} updated={_fmt_ts(it['updated_at'])}")
        print(f"=== PRS ({len(snap['prs'])}) ===")
        for pr in snap["prs"]:
            vis_part = f" vis={pr['visual_status']}" if pr.get("visual_status") else ""
            print(
                f"  {pr['repo']}#{pr['number']} sha={str(pr['head_sha'])[:10]} state={pr['state']} "
                f"rounds={pr['fix_round']} ci={pr['ci_status']} rev={pr['review_status']} adv={pr['adv_status']} "
                f"qa={pr['qa_status']}{vis_part} mq={pr['merge_status']} updated={_fmt_ts(pr['updated_at'])}"
            )
        print(f"=== RECENT RUNS ({len(snap['runs'])}) ===")
        for r in snap["runs"][:15]:
            print(
                f"  {_fmt_ts(r['created_at'])} {r['repo']} {r['item_kind']}#{r['item_number']} "
                f"role={r['role']} model={r['model']} status={r['status']} {r['duration_s']:.1f}s"
            )
        return 0

    if args.cmd == "init-labels":
        db = StateDB(cfg.globals.state_dir / "state.db")
        gh = GitHubClient(db)
        try:
            for r in cfg.repos:
                if args.repo and r.name != args.repo:
                    continue
                gh.init_labels(r.name)
                print(f"labels initialized: {r.name}")
        finally:
            db.close()
        return 0

    if args.cmd == "init-agents-md":
        matches = [r for r in cfg.repos if r.name == args.repo]
        if not matches:
            print(f"error: repo '{args.repo}' not found in config", file=sys.stderr)
            return 2
        repo_cfg = matches[0]
        block = render_agents_md(cfg.base_dir, repo_cfg)
        if not args.pr:
            path, changed = upsert_agents_md(repo_cfg.local_path, block)
            print(f"{'updated' if changed else 'unchanged'}: {path}")
            return 0

        wtm = WorktreeManager(cfg.globals.state_dir)
        branch = "docs/add-agents-md"
        with wtm.checkout(
            repo_cfg,
            f"init-agents-md-{repo_cfg.slug}",
            f"origin/{repo_cfg.default_branch}",
            branch=branch,
        ) as wt:
            _, changed = upsert_agents_md(wt, block)
            if not changed:
                print(f"already up to date on origin/{repo_cfg.default_branch}: {repo_cfg.name}")
                return 0
            wtm.git(wt, ["add", "AGENTS.md"])
            wtm.git(wt, ["commit", "-m", "docs: add standard AGENTS.md workflow guidelines"])
            wtm.git(wt, ["push", "-u", "origin", branch], timeout=180)

        db = StateDB(cfg.globals.state_dir / "state.db")
        gh = GitHubClient(db)
        try:
            pr_body = (
                "Adds the standard repository-root `AGENTS.md` so any local, remote, or cloud-hosted "
                "agent automatically follows the PR-only autonomous workflow.\n\n"
                "### Acceptance Criteria\n"
                f"1. `AGENTS.md` exists at the repository root on `{repo_cfg.default_branch}` with "
                "marker-delimited `gh-agent-orch` workflow instructions.\n"
                f"2. Instructions clearly tell agents never to push directly to `{repo_cfg.default_branch}`, "
                "to run the repository verification command when available, to open a Pull Request, and not to self-merge.\n"
                "3. No unrelated source or test files are modified and existing offline tests continue to pass.\n"
            )
            created = gh.create_pr(
                repo_cfg.name,
                base=repo_cfg.default_branch,
                head=branch,
                title="docs: add standard AGENTS.md workflow guidelines",
                body=pr_body,
                labels=["allow-meta-change"],
            )
        finally:
            db.close()
        print(json.dumps(created))
        if not args.no_poke:
            poked = poke_daemon(cfg.globals.state_dir)
            print(f"daemon_poked={poked}", file=sys.stderr)
        return 0

    if args.cmd == "run-once":
        orch = Orchestrator(cfg)
        try:
            n = orch.poll_and_dispatch(repo_filter=args.repo, wait=True)
            print(f"dispatched={n}")
        finally:
            orch.shutdown()
            orch.db.close()
        return 0

    if args.cmd == "issue":
        body = args.body
        if args.body_file:
            body = Path(args.body_file).read_text(encoding="utf-8")
        if body is None:
            print("error: provide --body or --body-file", file=sys.stderr)
            return 2
        labels = ["agent:todo", *args.label]
        db = StateDB(cfg.globals.state_dir / "state.db")
        gh = GitHubClient(db)
        try:
            created = gh.create_issue(args.repo, args.title, body, labels)
        finally:
            db.close()
        print(json.dumps(created))
        if not args.no_poke:
            poked = poke_daemon(cfg.globals.state_dir)
            print(f"daemon_poked={poked}", file=sys.stderr)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
