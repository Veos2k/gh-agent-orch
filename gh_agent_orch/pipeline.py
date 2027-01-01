"""Deterministic state machine & merge gatekeeper for gh-agent-orch."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any

from .config import AppConfig, RepoConfig, RoleConfig
from .db import StateDB
from .github import GitHubClient
from .runners import RunnerResult, run_agy, run_prime_agent
from .visual_probe import run_visual_probe
from .worktree import WorktreeManager, check_protected_paths, match_glob

log = logging.getLogger("gh_agent_orch.pipeline")

_CLOSES_RE = re.compile(r"\b(?:closes|fixes|resolves)\s+#(\d+)\b", re.IGNORECASE)
_ALL_STAGE_LABELS = (
    "stage:in-progress",
    "stage:needs-info",
    "stage:pr-open",
    "stage:needs-review",
    "stage:changes-requested",
    "stage:needs-qa",
    "stage:ready-to-merge",
    "stage:rejected",
    "stage:blocked",
)
_PASS_REVIEW_VERDICTS = ("APPROVE", "ACCEPT_WITH_FOLLOWUPS")
_PASS_QA_VERDICTS = ("PASS", "ACCEPT_WITH_FOLLOWUPS")
_PASS_VISUAL_VERDICTS = ("PASS", "ACCEPT_WITH_FOLLOWUPS")
_RUBRIC_FILES = ("QUALITY_BAR.md", "DESIGN_RUBRIC.md")


def _load_quality_rubrics(wt: Path) -> str:
    parts: list[str] = []
    for name in _RUBRIC_FILES:
        p = wt / name
        if p.is_file():
            content = p.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                parts.append(f"### Repository Quality Rubric: `{name}`\n{content[:6000]}")
    return "\n\n".join(parts)


def _pr_matching_globs(pr: dict[str, Any], globs: tuple[str, ...]) -> list[str]:
    files = pr.get("files") or []
    matched: list[str] = []
    for f in files:
        if not isinstance(f, dict):
            continue
        p = str(f.get("path") or "")
        if p and any(match_glob(p, g) for g in globs):
            matched.append(p)
    return matched


def _label_names(item: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for lbl in item.get("labels") or []:
        if isinstance(lbl, dict) and lbl.get("name"):
            out.add(str(lbl["name"]))
        elif isinstance(lbl, str):
            out.add(lbl)
    return out


def _linked_issue_number(pr: dict[str, Any]) -> int | None:
    body = str(pr.get("body") or "")
    m = _CLOSES_RE.search(body)
    if m:
        return int(m.group(1))
    branch = str(pr.get("headRefName") or "")
    bm = re.search(r"issue-(\d+)", branch)
    if bm:
        return int(bm.group(1))
    return None


def _slugify(raw: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    return (s[:40] or "task").strip("-")


def _changed_py_files(wt: Path, base_ref: str, head_ref: str) -> list[str]:
    proc = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{base_ref}...{head_ref}"],
        cwd=str(wt),
        capture_output=True,
        text=True,
        check=False,
    )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip().endswith(".py")]


def _diff_stats_and_tiny_docs_tests(pr: dict[str, Any], diff_text: str, max_lines: int) -> bool:
    files = pr.get("files") or []
    paths = [str(f.get("path") or "") for f in files if isinstance(f, dict)]
    if not paths:
        return False
    docs_or_tests = all(
        p.endswith(".md") or p.startswith("docs/") or p.startswith("tests/") or "/tests/" in p
        for p in paths
    )
    if not docs_or_tests:
        return False
    changed = 0
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            changed += 1
        elif line.startswith("-") and not line.startswith("---"):
            changed += 1
    return changed <= max_lines


def _run_deterministic_ci(repo_cfg: RepoConfig, wt: Path, base_ref: str, head_ref: str, *, allow_meta: bool) -> tuple[bool, str]:
    logs: list[str] = []
    # 1. Protected paths check
    violations = check_protected_paths(wt, base_ref, head_ref, repo_cfg.protected_globs, allow_meta=allow_meta)
    if violations:
        return False, "Protected-path policy violations:\n- " + "\n- ".join(violations)
    logs.append("Protected paths: OK")

    # 2. py_compile on changed .py files
    py_files = _changed_py_files(wt, base_ref, head_ref)
    if py_files:
        # Derive python binary from test_command if it starts with a path to python
        py_bin = "python3"
        if repo_cfg.test_command:
            first_tok = repo_cfg.test_command.split()[0]
            if "python" in first_tok and Path(first_tok).exists():
                py_bin = first_tok
        comp = subprocess.run(
            [py_bin, "-m", "py_compile", *py_files],
            cwd=str(wt),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if comp.returncode != 0:
            return False, f"py_compile failed:\n{(comp.stderr or comp.stdout).strip()[-3000:]}"
        logs.append(f"py_compile ({len(py_files)} files): OK")

    # 3. Repository test command
    if repo_cfg.test_command:
        test_proc = subprocess.run(
            repo_cfg.test_command,
            cwd=str(wt),
            shell=True,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        combined = ((test_proc.stdout or "") + "\n" + (test_proc.stderr or "")).strip()
        if test_proc.returncode != 0:
            return False, f"test_command failed (exit {test_proc.returncode}):\n{combined[-4000:]}"
        logs.append(f"test_command (exit 0): OK\n{combined[-1500:]}")
    else:
        logs.append("test_command: not configured (skipped)")

    return True, "\n".join(logs)


def _format_explorer_comment(brief: dict[str, Any], role: RoleConfig, duration_s: float) -> str:
    acs = "\n".join(
        f"- **{ac['id']}**: {ac['criterion']} *(verify: {ac['verification_hint']})*"
        for ac in brief.get("acceptance_criteria", [])
    )
    files = "\n".join(
        f"- `{f['path']}` ({f['lines']}): {f['reason']}"
        for f in brief.get("relevant_files", [])
    )
    edges = "\n".join(f"- {e}" for e in brief.get("edge_cases", []))
    steps = "\n".join(f"{i}. {s}" for i, s in enumerate(brief.get("plan_steps", []), 1))
    qs = brief.get("clarifying_questions") or []
    q_block = ("\n\n**Clarifying questions:**\n" + "\n".join(f"- {q}" for q in qs)) if qs else ""
    return (
        f"### Context Explorer Brief (`{role.model}` / `{role.effort}`, {duration_s:.1f}s)\n\n"
        f"**Actionable:** `{brief.get('actionable')}` | **Type:** `{brief.get('issue_type')}` | "
        f"**Branch slug:** `{brief.get('branch_slug')}`\n\n"
        f"{brief.get('summary', '')}\n\n"
        f"**Acceptance Criteria:**\n{acs or '- (none)'}\n\n"
        f"**Relevant Files:**\n{files or '- (none)'}\n\n"
        f"**Edge Cases:**\n{edges or '- (none)'}\n\n"
        f"**Implementation Plan:**\n{steps or '1. (none)'}"
        f"{q_block}"
    )


def _format_review_comment(review: dict[str, Any], role: RoleConfig, head_sha: str, duration_s: float) -> str:
    verdict = review.get("verdict", "REQUEST_CHANGES")
    risk = review.get("risk_level", "medium")
    icon_map = {
        "APPROVE": "PASS",
        "ACCEPT_WITH_FOLLOWUPS": "ACCEPT WITH FOLLOW-UPS",
        "REQUEST_CHANGES": "CHANGES REQUESTED",
        "REJECT": "REJECTED",
    }
    icon = icon_map.get(verdict, verdict)
    blocks = review.get("blocking_issues") or []
    block_md = (
        "\n".join(
            f"- **[{b['severity']}]** `{b['file']}:{b['line']}` — **{b['title']}**\n"
            f"  - Evidence: {b['evidence']}\n"
            f"  - Suggested fix: {b['suggested_fix']}"
            for b in blocks
        )
        if blocks
        else "- None."
    )
    follow_ups = review.get("follow_up_issues") or []
    fu_md = (
        "\n\n**Follow-up issues to file on merge:**\n"
        + "\n".join(f"- **[{f.get('severity', 'LOW')}]** {f.get('title', '')}" for f in follow_ups)
        if follow_ups
        else ""
    )
    reason = review.get("reject_reason")
    reason_md = f"\n\n**Reject reason:** {reason}" if reason else ""
    notes = review.get("non_blocking_notes") or []
    notes_md = ("\n\n**Non-blocking notes:**\n" + "\n".join(f"- {n}" for n in notes)) if notes else ""
    return (
        f"### Code Review — {icon} (`{role.model}` / `{role.effort}`, {duration_s:.1f}s)\n"
        f"**Commit:** `{head_sha[:12]}` | **Verdict:** `{verdict}` | **Risk:** `{risk}`\n\n"
        f"{review.get('summary', '')}"
        f"{reason_md}\n\n"
        f"**Blocking issues ({len(blocks)}):**\n{block_md}"
        f"{fu_md}"
        f"{notes_md}"
    )


def _format_adv_comment(adv: dict[str, Any], role: RoleConfig, head_sha: str, duration_s: float) -> str:
    status = adv.get("status", "DEFECTS_FOUND")
    defects = adv.get("confirmed_defects") or []
    probes = adv.get("probes_run") or []
    gaps = adv.get("coverage_gaps") or []
    d_md = (
        "\n".join(
            f"- **[{d['severity']}]** `{d['file']}` — **{d['title']}**\n"
            f"  - Repro: `{d['reproduction']}`\n"
            f"  - Expected: {d['expected']}\n"
            f"  - Actual: {d['actual']}"
            for d in defects
        )
        if defects
        else "- None reproduced."
    )
    p_md = (
        "\n".join(f"- `{p['result']}` **{p['name']}** (`{p['target']}`): {p['details']}" for p in probes[:20])
        if probes
        else "- (none)"
    )
    g_md = ("\n\n**Coverage gaps:**\n" + "\n".join(f"- {g}" for g in gaps)) if gaps else ""
    return (
        f"### Adversarial Stress Test — `{status}` (`{role.model}` / `{role.effort}`, {duration_s:.1f}s)\n"
        f"**Commit:** `{head_sha[:12]}` | **Baseline passed:** `{adv.get('baseline_passed')}` | "
        f"**Probes:** `{len(probes)}` | **Confirmed defects:** `{len(defects)}`\n\n"
        f"{adv.get('summary', '')}\n\n"
        f"**Confirmed defects:**\n{d_md}\n\n"
        f"**Probes executed:**\n{p_md}"
        f"{g_md}"
    )


def _format_qa_comment(qa: dict[str, Any], model_used: str, head_sha: str, duration_s: float) -> str:
    verdict = qa.get("verdict", "FAIL")
    rows = "\n".join(
        f"| {r['id']} | {r['criterion']} | `{r['status']}` | {r['evidence']} |"
        for r in qa.get("ac_matrix", [])
    )
    reason = qa.get("reject_reason")
    reason_md = f"\n\n**Reject reason:** {reason}" if reason else ""
    fixes = qa.get("required_fixes") or []
    fixes_md = ("\n\n**Required fixes:**\n" + "\n".join(f"- {f}" for f in fixes)) if fixes else ""
    follow_ups = qa.get("follow_up_issues") or []
    fu_md = (
        "\n\n**Follow-up issues to file on merge:**\n"
        + "\n".join(f"- **[{f.get('severity', 'LOW')}]** {f.get('title', '')}" for f in follow_ups)
        if follow_ups
        else ""
    )
    notes = qa.get("notes") or []
    notes_md = ("\n\n**Notes:**\n" + "\n".join(f"- {n}" for n in notes)) if notes else ""
    return (
        f"### Independent QA Verification — `{verdict}` (`{model_used}`, {duration_s:.1f}s)\n"
        f"**Commit:** `{head_sha[:12]}` | **Risk:** `{qa.get('risk_level', 'medium')}`\n\n"
        f"{qa.get('summary', '')}"
        f"{reason_md}\n\n"
        f"| AC | Criterion | Status | Evidence |\n"
        f"| :--- | :--- | :--- | :--- |\n"
        f"{rows}"
        f"{fixes_md}"
        f"{fu_md}"
        f"{notes_md}"
    )


def _format_visual_comment(
    vis: dict[str, Any],
    probe_summary: dict[str, Any],
    role: RoleConfig,
    head_sha: str,
    duration_s: float,
) -> str:
    verdict = vis.get("verdict", "REQUEST_CHANGES")
    issues = vis.get("issues") or []
    i_md = (
        "\n".join(
            f"- **[{i['severity']}]** `{i['category']}` @ `{i['route']}` (`{i['viewport']}`) — `{i['element']}`\n"
            f"  - Evidence: {i['evidence']}\n"
            f"  - Fix: {i['suggested_fix']}"
            for i in issues
        )
        if issues
        else "- None."
    )
    reason = vis.get("reject_reason")
    reason_md = f"\n\n**Reject reason:** {reason}" if reason else ""
    follow_ups = vis.get("follow_up_issues") or []
    fu_md = (
        "\n\n**Follow-up issues to file on merge:**\n"
        + "\n".join(f"- **[{f.get('severity', 'LOW')}]** {f.get('title', '')}" for f in follow_ups)
        if follow_ups
        else ""
    )
    caps = probe_summary.get("captures") or []
    cap_md = ", ".join(f"`{c['label']}:{c['route']}@{c['viewport']}` ({c['defect_count']} DOM)" for c in caps)
    notes = vis.get("notes") or []
    notes_md = ("\n\n**Notes:**\n" + "\n".join(f"- {n}" for n in notes)) if notes else ""
    return (
        f"### Visual & Usability Critic — `{verdict}` (`{role.model}`, {duration_s:.1f}s)\n"
        f"**Commit:** `{head_sha[:12]}` | **Captures:** {cap_md or 'none'}\n\n"
        f"{vis.get('summary', '')}"
        f"{reason_md}\n\n"
        f"**Visual/Usability issues ({len(issues)}):**\n{i_md}"
        f"{fu_md}"
        f"{notes_md}"
    )


class Orchestrator:
    def __init__(
        self,
        cfg: AppConfig,
        *,
        db: StateDB | None = None,
        gh: GitHubClient | None = None,
        worktrees: WorktreeManager | None = None,
    ) -> None:
        self.cfg = cfg
        self.state_dir = cfg.globals.state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db = db or StateDB(self.state_dir / "state.db")
        self.gh = gh or GitHubClient(self.db)
        self.worktrees = worktrees or WorktreeManager(self.state_dir)
        self._in_flight_lock = threading.Lock()
        self._in_flight: set[tuple[str, str, int]] = set()
        self._executor = ThreadPoolExecutor(max_workers=max(1, cfg.globals.max_concurrent_jobs))

    def shutdown(self) -> None:
        self._executor.shutdown(wait=True)

    def _run_role(
        self,
        role_name: str,
        *,
        repo: str,
        repo_slug: str,
        item_kind: str,
        item_number: int,
        head_sha: str | None,
        cwd: Path,
        task_prompt: str,
        model_override: str | None = None,
        extra_dirs: list[Path] | None = None,
        attachments: list[Path] | None = None,
    ) -> RunnerResult:
        role = self.cfg.roles[role_name]
        item_label = f"{item_kind}-{item_number}"
        if role.runner == "prime-agent":
            res = run_prime_agent(
                role,
                cwd=cwd,
                task_prompt=task_prompt,
                state_dir=self.state_dir,
                repo_slug=repo_slug,
                item_label=item_label,
                attachments=attachments,
            )
        elif role.runner == "agy":
            res = run_agy(
                role,
                cwd=cwd,
                task_prompt=task_prompt,
                state_dir=self.state_dir,
                repo_slug=repo_slug,
                item_label=item_label,
                model_override=model_override,
                extra_dirs=extra_dirs,
            )
        else:
            raise ValueError(f"Unknown runner '{role.runner}' for role '{role_name}'")
        self.db.record_run(
            repo=repo,
            item_kind=item_kind,
            item_number=item_number,
            head_sha=head_sha,
            role=role_name,
            runner=role.runner,
            model=model_override or role.model,
            effort=role.effort,
            status="ok" if res.ok else "error",
            duration_s=res.duration_s,
            log_path=str(res.log_path),
            summary=res.error or (res.data.get("summary") if isinstance(res.data, dict) else res.text[:240]),
        )
        return res

    def _set_stage_label(self, kind: str, repo: str, number: int, target: str, *, remove_todo: bool = False) -> None:
        remove = [lbl for lbl in _ALL_STAGE_LABELS if lbl != target]
        if remove_todo:
            remove.append("agent:todo")
        if kind == "issue":
            self.gh.edit_issue_labels(repo, number, add=[target], remove=remove)
        else:
            self.gh.edit_pr_labels(repo, number, add=[target], remove=remove)

    def _claim(self, repo: str, kind: str, number: int) -> bool:
        key = (repo, kind, number)
        with self._in_flight_lock:
            if key in self._in_flight:
                return False
            self._in_flight.add(key)
            return True

    def _release(self, repo: str, kind: str, number: int) -> None:
        with self._in_flight_lock:
            self._in_flight.discard((repo, kind, number))

    def poll_and_dispatch(self, *, repo_filter: str | None = None, wait: bool = False) -> int:
        dispatched = 0
        futures = []
        for repo_cfg in self.cfg.repos:
            if repo_filter and repo_cfg.name != repo_filter:
                continue
            try:
                issues, issues_304 = self.gh.list_todo_issues(repo_cfg.name)
                if not issues_304:
                    log.debug("Polled %s issues: %d candidate(s)", repo_cfg.name, len(issues))
                for issue in issues:
                    num = int(issue["number"])
                    labels = _label_names(issue)
                    if "agent:ignore" in labels or "stage:blocked" in labels or "stage:needs-info" in labels:
                        continue
                    existing = self.db.get_issue(repo_cfg.name, num)
                    if existing and existing.get("state") in ("pr_open", "blocked", "needs_info"):
                        continue
                    if not self._claim(repo_cfg.name, "issue", num):
                        continue
                    dispatched += 1
                    futures.append(self._executor.submit(self._safe_process_issue, repo_cfg, num))
            except Exception as exc:
                log.exception("Failed polling issues for %s: %s", repo_cfg.name, exc)

            try:
                prs, prs_304 = self.gh.list_open_prs(repo_cfg.name)
                if not prs_304:
                    log.debug("Polled %s PRs: %d open", repo_cfg.name, len(prs))
                for pr_summary in prs:
                    num = int(pr_summary["number"])
                    if pr_summary.get("draft"):
                        continue
                    labels = _label_names(pr_summary)
                    if "agent:ignore" in labels or "stage:blocked" in labels or "stage:rejected" in labels:
                        continue
                    head_sha = str((pr_summary.get("head") or {}).get("sha") or "")
                    existing = self.db.get_pr(repo_cfg.name, num)
                    if existing and existing.get("head_sha") == head_sha and existing.get("state") in ("merged", "blocked", "rejected"):
                        continue
                    if not self._claim(repo_cfg.name, "pr", num):
                        continue
                    dispatched += 1
                    futures.append(self._executor.submit(self._safe_process_pr, repo_cfg, num))
            except Exception as exc:
                log.exception("Failed polling PRs for %s: %s", repo_cfg.name, exc)

        if wait and futures:
            for fut in futures:
                fut.result()
        return dispatched

    def _safe_process_issue(self, repo_cfg: RepoConfig, issue_number: int) -> None:
        try:
            pr_num = self.process_issue(repo_cfg, issue_number)
        except Exception as exc:
            log.exception("Error processing %s issue #%d: %s", repo_cfg.name, issue_number, exc)
            self.db.upsert_issue(repo_cfg.name, issue_number, state="blocked", last_error=str(exc))
            try:
                self._set_stage_label("issue", repo_cfg.name, issue_number, "stage:blocked", remove_todo=True)
                self.gh.comment_issue(
                    repo_cfg.name,
                    issue_number,
                    f"### Pipeline Blocked\nUnexpected error during autonomous issue processing:\n```\n{exc}\n```",
                )
            except Exception:
                pass
            pr_num = None
        finally:
            self._release(repo_cfg.name, "issue", issue_number)

        # Immediately chain into PR pipeline so there is zero polling wait
        if pr_num is not None and self._claim(repo_cfg.name, "pr", pr_num):
            self._safe_process_pr(repo_cfg, pr_num)

    def _safe_process_pr(self, repo_cfg: RepoConfig, pr_number: int) -> None:
        try:
            self.process_pr(repo_cfg, pr_number)
        except Exception as exc:
            log.exception("Error processing %s PR #%d: %s", repo_cfg.name, pr_number, exc)
            pr_row = self.db.get_pr(repo_cfg.name, pr_number)
            if pr_row:
                self.db.update_pr(repo_cfg.name, pr_number, state="blocked", last_error=str(exc))
            try:
                self._set_stage_label("pr", repo_cfg.name, pr_number, "stage:blocked")
                self.gh.comment_pr(
                    repo_cfg.name,
                    pr_number,
                    f"### Pipeline Blocked\nUnexpected error during autonomous PR processing:\n```\n{exc}\n```",
                )
            except Exception:
                pass
        finally:
            self._release(repo_cfg.name, "pr", pr_number)

    def process_issue(self, repo_cfg: RepoConfig, issue_number: int) -> int | None:
        issue = self.gh.get_issue(repo_cfg.name, issue_number)
        labels = _label_names(issue)
        if issue.get("state") != "OPEN" or "agent:ignore" in labels or "stage:blocked" in labels:
            return None
        allow_meta = "allow-meta-change" in labels

        log.info("[%s] Starting Issue #%d: %s", repo_cfg.name, issue_number, issue.get("title"))
        self.db.upsert_issue(repo_cfg.name, issue_number, state="in_progress")
        self._set_stage_label("issue", repo_cfg.name, issue_number, "stage:in-progress", remove_todo=True)

        # Stage 0: Explorer (local/local max, read-only)
        with self.worktrees.checkout(
            repo_cfg, f"issue-{issue_number}-explore", f"origin/{repo_cfg.default_branch}"
        ) as wt:
            explorer_prompt = (
                f"Repository: `{repo_cfg.name}` (default branch: `{repo_cfg.default_branch}`)\n"
                f"Issue #{issue_number}: {issue.get('title')}\n\n"
                f"Issue body:\n{issue.get('body') or '(empty)'}\n\n"
                f"Repository test command: `{repo_cfg.test_command}`\n\n"
                "Explore the repository read-only and produce the structured JSON implementation brief."
            )
            exp_res = self._run_role(
                "explorer",
                repo=repo_cfg.name,
                repo_slug=repo_cfg.slug,
                item_kind="issue",
                item_number=issue_number,
                head_sha=None,
                cwd=wt,
                task_prompt=explorer_prompt,
            )

        if not exp_res.ok or not exp_res.data:
            raise RuntimeError(f"Explorer failed: {exp_res.error} (log: {exp_res.log_path})")

        brief = exp_res.data
        self.gh.comment_issue(
            repo_cfg.name,
            issue_number,
            _format_explorer_comment(brief, self.cfg.roles["explorer"], exp_res.duration_s),
        )
        if not brief.get("actionable", False):
            self.db.upsert_issue(repo_cfg.name, issue_number, state="needs_info", brief=brief)
            self._set_stage_label("issue", repo_cfg.name, issue_number, "stage:needs-info")
            return None

        issue_type = str(brief.get("issue_type") or "feat")
        slug = _slugify(str(brief.get("branch_slug") or issue.get("title") or "task"))
        branch = f"agent/issue-{issue_number}-{slug}"
        self.db.upsert_issue(repo_cfg.name, issue_number, state="coding", branch=branch, brief=brief)

        # Stage 1: Coder (agy Orchestrator) on isolated feature branch worktree
        with self.worktrees.checkout(
            repo_cfg,
            f"issue-{issue_number}-code",
            f"origin/{repo_cfg.default_branch}",
            branch=branch,
        ) as wt:
            coder_prompt = (
                f"Repository: `{repo_cfg.name}`\n"
                f"Branch: `{branch}` (branched from `origin/{repo_cfg.default_branch}`)\n"
                f"Issue #{issue_number}: {issue.get('title')}\n\n"
                f"Issue body:\n{issue.get('body') or '(empty)'}\n\n"
                f"Repository test command (MUST pass before finishing):\n`{repo_cfg.test_command}`\n\n"
                f"Explorer Brief (verified starting point — double-check files yourself):\n"
                f"```json\n{json.dumps(brief, indent=2)}\n```\n\n"
                f"Implement the issue cleanly, add tests covering every AC and edge case, run `{repo_cfg.test_command}` "
                f"until passing, and commit your changes on `{branch}` using a Conventional Commit message. "
                "Do NOT push or merge — the orchestrator will verify, push, and open the PR."
            )
            code_res = self._run_role(
                "coder",
                repo=repo_cfg.name,
                repo_slug=repo_cfg.slug,
                item_kind="issue",
                item_number=issue_number,
                head_sha=None,
                cwd=wt,
                task_prompt=coder_prompt,
            )
            if not code_res.ok:
                raise RuntimeError(f"Coder failed: {code_res.error} (log: {code_res.log_path})")

            # Fallback auto-commit if coder left clean edits without committing (never stage worktree symlinks)
            for rel in repo_cfg.worktree_symlinks:
                cand = wt / rel
                if cand.is_symlink():
                    cand.unlink()
            dirty = self.worktrees.git(wt, ["status", "--porcelain"]).stdout.strip()
            if dirty:
                self.worktrees.git(wt, ["add", "-A"])
                commit_msg = f"{issue_type}: resolve #{issue_number} {str(issue.get('title') or '').strip()}"
                self.worktrees.git(wt, ["commit", "-m", commit_msg[:120]])

            ahead = int(
                self.worktrees.git(wt, ["rev-list", "--count", f"origin/{repo_cfg.default_branch}..HEAD"]).stdout.strip()
            )
            if ahead == 0:
                raise RuntimeError("Coder completed with zero commits ahead of default branch")

            violations = check_protected_paths(
                wt, f"origin/{repo_cfg.default_branch}", "HEAD", repo_cfg.protected_globs, allow_meta=allow_meta
            )
            if violations:
                raise RuntimeError("Protected-path violation:\n- " + "\n- ".join(violations))

            head_sha = self.worktrees.git(wt, ["rev-parse", "HEAD"]).stdout.strip()
            self.worktrees.git(wt, ["push", "-u", "origin", branch], timeout=180)

        pr_title = str(issue.get("title") or f"Resolve issue #{issue_number}")
        pr_body = (
            f"Closes #{issue_number}\n\n"
            f"## Summary\n{brief.get('summary', '')}\n\n"
            f"## Acceptance Criteria\n"
            + "\n".join(f"- [x] **{ac['id']}**: {ac['criterion']}" for ac in brief.get("acceptance_criteria", []))
            + f"\n\n---\n_Generated autonomously by `gh-agent-orch` (Explorer: `{self.cfg.roles['explorer'].model}` `{self.cfg.roles['explorer'].effort}`, Coder: `{self.cfg.roles['coder'].model}`)._"
        )
        pr_created = self.gh.create_pr(
            repo_cfg.name,
            base=repo_cfg.default_branch,
            head=branch,
            title=pr_title,
            body=pr_body,
            labels=["stage:needs-review"],
        )
        pr_num = int(pr_created["number"])
        self.db.upsert_issue(repo_cfg.name, issue_number, state="pr_open", pr_number=pr_num, branch=branch)
        self.db.ensure_pr_for_sha(repo_cfg.name, pr_num, head_sha, branch=branch, issue_number=issue_number)
        self._set_stage_label("issue", repo_cfg.name, issue_number, "stage:pr-open")
        self.gh.comment_issue(
            repo_cfg.name,
            issue_number,
            f"Opened autonomous PR #{pr_num}: {pr_created['url']} (`{head_sha[:12]}`).",
        )
        log.info("[%s] Issue #%d -> opened PR #%d (%s)", repo_cfg.name, issue_number, pr_num, head_sha[:12])
        return pr_num

    def _run_fixer_and_push(
        self,
        repo_cfg: RepoConfig,
        pr: dict[str, Any],
        *,
        reason: str,
        feedback: str,
        merge_conflict: bool = False,
    ) -> bool:
        pr_num = int(pr["number"])
        branch = str(pr["headRefName"])
        head_sha = str(pr["headRefOid"])
        labels = _label_names(pr)
        allow_meta = "allow-meta-change" in labels

        fix_round = self.db.increment_pr_fix_round(repo_cfg.name, pr_num)
        if fix_round > self.cfg.globals.max_fix_rounds:
            self.db.update_pr(repo_cfg.name, pr_num, state="blocked", last_error=f"Exceeded max_fix_rounds: {reason}")
            self._set_stage_label("pr", repo_cfg.name, pr_num, "stage:blocked")
            self.gh.comment_pr(
                repo_cfg.name,
                pr_num,
                f"### Pipeline Blocked — Max Fix Rounds ({self.cfg.globals.max_fix_rounds}) Exceeded\n"
                f"**Last failure ({reason}):**\n\n{feedback[:4000]}",
            )
            return False

        self._set_stage_label("pr", repo_cfg.name, pr_num, "stage:changes-requested")
        self.gh.comment_pr(
            repo_cfg.name,
            pr_num,
            f"### Automated Fix Round {fix_round}/{self.cfg.globals.max_fix_rounds}\n"
            f"Dispatching Coder (`{self.cfg.roles['coder'].model}`) to address: **{reason}**.",
        )

        with self.worktrees.checkout(
            repo_cfg,
            f"pr-{pr_num}-fix-{fix_round}",
            f"origin/{branch}",
            branch=branch,
        ) as wt:
            merge_note = ""
            if merge_conflict:
                m_proc = self.worktrees.git(wt, ["merge", "--no-edit", f"origin/{repo_cfg.default_branch}"], check=False)
                if m_proc.returncode != 0:
                    merge_note = (
                        f"A merge with `origin/{repo_cfg.default_branch}` is in progress and has conflicts. "
                        f"Resolve all conflict markers cleanly, run tests, and finish the merge commit.\n\n"
                        f"git merge output:\n{m_proc.stdout}\n{m_proc.stderr}\n\n"
                    )

            fix_prompt = (
                f"Repository: `{repo_cfg.name}`\n"
                f"Pull Request #{pr_num}: {pr.get('title')}\n"
                f"Branch: `{branch}` (at `{head_sha[:12]}`)\n"
                f"Fix Round: {fix_round}/{self.cfg.globals.max_fix_rounds}\n"
                f"Reason: {reason}\n\n"
                f"{merge_note}"
                f"Feedback / Failures to fix:\n{feedback}\n\n"
                f"Repository test command (MUST pass):\n`{repo_cfg.test_command}`\n\n"
                f"Apply minimal clean fixes, update/add tests verifying each fix, run `{repo_cfg.test_command}` "
                f"until passing, and commit on `{branch}`. Do NOT push or merge."
            )
            fix_res = self._run_role(
                "coder",
                repo=repo_cfg.name,
                repo_slug=repo_cfg.slug,
                item_kind="pr",
                item_number=pr_num,
                head_sha=head_sha,
                cwd=wt,
                task_prompt=fix_prompt,
            )
            if not fix_res.ok:
                raise RuntimeError(f"Fixer failed on round {fix_round}: {fix_res.error} (log: {fix_res.log_path})")

            for rel in repo_cfg.worktree_symlinks:
                cand = wt / rel
                if cand.is_symlink():
                    cand.unlink()
            dirty = self.worktrees.git(wt, ["status", "--porcelain"]).stdout.strip()
            if dirty:
                self.worktrees.git(wt, ["add", "-A"])
                self.worktrees.git(wt, ["commit", "-m", f"fix: address {reason.lower()} on PR #{pr_num} (round {fix_round})"])

            new_sha = self.worktrees.git(wt, ["rev-parse", "HEAD"]).stdout.strip()
            if new_sha == head_sha:
                self.db.update_pr(repo_cfg.name, pr_num, state="blocked", last_error="Fixer made no new commit")
                self._set_stage_label("pr", repo_cfg.name, pr_num, "stage:blocked")
                self.gh.comment_pr(
                    repo_cfg.name,
                    pr_num,
                    f"### Pipeline Blocked\nFix round {fix_round} produced no new commits for `{reason}`.",
                )
                return False

            violations = check_protected_paths(
                wt, f"origin/{repo_cfg.default_branch}", "HEAD", repo_cfg.protected_globs, allow_meta=allow_meta
            )
            if violations:
                raise RuntimeError("Fixer violated protected paths:\n- " + "\n- ".join(violations))

            self.worktrees.git(wt, ["push", "origin", branch], timeout=180)
            self.db.ensure_pr_for_sha(repo_cfg.name, pr_num, new_sha, branch=branch)
            self._set_stage_label("pr", repo_cfg.name, pr_num, "stage:needs-review")
            return True

    def _reject_pr(
        self,
        repo_cfg: RepoConfig,
        pr_number: int,
        head_sha: str,
        *,
        status_context: str,
        stage: str,
        reason: str,
        summary: str,
    ) -> None:
        self.gh.set_commit_status(
            repo_cfg.name, head_sha, status_context, "failure", f"REJECTED: {reason}"
        )
        self.db.update_pr(repo_cfg.name, pr_number, state="rejected", last_error=f"{stage}: {reason}")
        self._set_stage_label("pr", repo_cfg.name, pr_number, "stage:rejected")
        comment = (
            f"### PR Rejected by {stage} (`{head_sha[:12]}`)\n\n"
            f"**Reason:** {reason}\n\n"
            f"{summary}\n\n"
            "_This PR was closed automatically without running additional fix rounds. "
            "If you want to pursue a revised or split approach, open a fresh PR._"
        )
        self.gh.close_pr(repo_cfg.name, pr_number, comment=comment)
        log.info("[%s] PR #%d rejected by %s: %s", repo_cfg.name, pr_number, stage, reason)

    def _create_follow_up_issues(
        self,
        repo_cfg: RepoConfig,
        pr_number: int,
        items: list[dict[str, Any]],
    ) -> list[str]:
        seen: set[str] = set()
        created_refs: list[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            key = title.lower()
            if key in seen:
                continue
            seen.add(key)
            sev = str(item.get("severity") or "LOW").upper()
            src = str(item.get("_source") or "quality-gate")
            body = (
                f"Follow-up filed automatically from merged PR #{pr_number} (`ACCEPT_WITH_FOLLOWUPS`, "
                f"source: `{src}`, severity: `{sev}`).\n\n"
                f"{str(item.get('body') or '').strip()}\n"
            )
            try:
                created = self.gh.create_issue(repo_cfg.name, title, body, ["backlog"])
                created_refs.append(f"#{created['number']} ({title})")
            except Exception as exc:
                log.warning("[%s] Failed creating follow-up issue %r: %s", repo_cfg.name, title, exc)
        return created_refs

    def process_pr(self, repo_cfg: RepoConfig, pr_number: int) -> None:
        while True:
            pr = self.gh.get_pr(repo_cfg.name, pr_number)
            labels = _label_names(pr)
            if (
                pr.get("state") != "OPEN"
                or pr.get("isDraft")
                or "agent:ignore" in labels
                or "stage:blocked" in labels
                or "stage:rejected" in labels
            ):
                return
            allow_meta = "allow-meta-change" in labels
            head_sha = str(pr["headRefOid"])
            branch = str(pr["headRefName"])
            issue_num = _linked_issue_number(pr)
            pr_row = self.db.ensure_pr_for_sha(
                repo_cfg.name, pr_number, head_sha, branch=branch, issue_number=issue_num
            )
            log.info("[%s] Processing PR #%d @ %s (fix_round=%d)", repo_cfg.name, pr_number, head_sha[:12], pr_row["fix_round"])

            issue_context = ""
            if issue_num is not None:
                try:
                    iss = self.gh.get_issue(repo_cfg.name, issue_num)
                    issue_context = (
                        f"Linked Issue #{issue_num}: {iss.get('title')}\n"
                        f"{iss.get('body') or '(empty)'}\n"
                    )
                    iss_row = self.db.get_issue(repo_cfg.name, issue_num)
                    if iss_row and iss_row.get("brief_json"):
                        issue_context += f"\nExplorer Brief JSON:\n{iss_row['brief_json']}\n"
                except Exception as exc:
                    issue_context = f"(Could not fetch linked issue #{issue_num}: {exc})"

            # Stage 2: Deterministic CI
            if pr_row.get("ci_status") != "success":
                self.gh.set_commit_status(repo_cfg.name, head_sha, "agent/ci", "pending", "Running local CI checks")
                with self.worktrees.checkout(repo_cfg, f"pr-{pr_number}-ci", head_sha) as wt:
                    ci_ok, ci_out = _run_deterministic_ci(
                        repo_cfg, wt, f"origin/{repo_cfg.default_branch}", "HEAD", allow_meta=allow_meta
                    )
                if not ci_ok:
                    self.gh.set_commit_status(repo_cfg.name, head_sha, "agent/ci", "failure", "Deterministic CI failed")
                    self.db.update_pr(repo_cfg.name, pr_number, ci_status="failure", last_error=ci_out[:1000])
                    self.gh.comment_pr(
                        repo_cfg.name,
                        pr_number,
                        f"### Deterministic CI Failed (`{head_sha[:12]}`)\n```\n{ci_out[:4000]}\n```",
                    )
                    if self._run_fixer_and_push(repo_cfg, pr, reason="CI failure", feedback=ci_out):
                        continue
                    return
                self.gh.set_commit_status(repo_cfg.name, head_sha, "agent/ci", "success", "Local CI and policy checks passed")
                self.db.update_pr(repo_cfg.name, pr_number, ci_status="success")
                pr_row = self.db.get_pr(repo_cfg.name, pr_number) or pr_row
            else:
                ci_out = "Passed earlier on this exact SHA."

            diff_text = self.gh.get_pr_diff(repo_cfg.name, pr_number)

            # Stage 3 (Code Review) + Stage 4A (Adversarial Tester) IN PARALLEL
            rev_role = self.cfg.roles["reviewer"]
            adv_role = self.cfg.roles["adversarial_tester"]
            rev_label = f"{rev_role.model} ({rev_role.effort})" if rev_role.effort else rev_role.model
            adv_label = f"{adv_role.model} ({adv_role.effort})" if adv_role.effort else adv_role.model
            need_review = pr_row.get("review_status") is None
            need_adv = pr_row.get("adv_status") is None
            if need_review or need_adv:
                self._set_stage_label("pr", repo_cfg.name, pr_number, "stage:needs-review")
                if need_review:
                    self.gh.set_commit_status(
                        repo_cfg.name, head_sha, "agent/review", "pending", f"{rev_label} review running"
                    )

                def _do_review() -> RunnerResult:
                    with self.worktrees.checkout(repo_cfg, f"pr-{pr_number}-review", head_sha, fetch_first=False) as rwt:
                        rubrics = _load_quality_rubrics(rwt)
                        rubric_block = f"\n\n{rubrics}\n" if rubrics else ""
                        rev_prompt = (
                            f"Repository: `{repo_cfg.name}`\n"
                            f"PR #{pr_number}: {pr.get('title')} (`{branch}` @ `{head_sha[:12]}`)\n"
                            f"PR body:\n{pr.get('body') or '(empty)'}\n\n"
                            f"{issue_context}"
                            f"{rubric_block}\n"
                            f"Deterministic CI status: PASSED\n\n"
                            f"PR Diff:\n```diff\n{diff_text[:45000]}\n```\n\n"
                            "Inspect any surrounding files/tests you need in the read-only worktree, and return "
                            "your strict JSON verdict."
                        )
                        res = self._run_role(
                            "reviewer",
                            repo=repo_cfg.name,
                            repo_slug=repo_cfg.slug,
                            item_kind="pr",
                            item_number=pr_number,
                            head_sha=head_sha,
                            cwd=rwt,
                            task_prompt=rev_prompt,
                        )
                        dirty = self.worktrees.git(rwt, ["status", "--porcelain"]).stdout.strip()
                        if dirty:
                            raise RuntimeError(f"Reviewer mutated read-only worktree: {dirty[:300]}")
                        return res

                def _do_adv() -> RunnerResult:
                    with self.worktrees.checkout(repo_cfg, f"pr-{pr_number}-adv", head_sha, fetch_first=False) as awt:
                        adv_prompt = (
                            f"Repository: `{repo_cfg.name}`\n"
                            f"PR #{pr_number}: {pr.get('title')} (`{branch}` @ `{head_sha[:12]}`)\n"
                            f"PR body:\n{pr.get('body') or '(empty)'}\n\n"
                            f"{issue_context}\n"
                            f"Repository baseline test command: `{repo_cfg.test_command}`\n\n"
                            f"PR Diff:\n```diff\n{diff_text[:45000]}\n```\n\n"
                            "Run the baseline test command, then write and execute temporary adversarial probe "
                            "scripts under `/tmp/` to try to break the implementation and check for regressions. "
                            "Do NOT modify repository files. Return strict JSON matching the schema."
                        )
                        return self._run_role(
                            "adversarial_tester",
                            repo=repo_cfg.name,
                            repo_slug=repo_cfg.slug,
                            item_kind="pr",
                            item_number=pr_number,
                            head_sha=head_sha,
                            cwd=awt,
                            task_prompt=adv_prompt,
                        )

                # Pre-fetch once before parallel worktrees
                self.worktrees.fetch(repo_cfg)
                rev_res: RunnerResult | None = None
                adv_res: RunnerResult | None = None
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_rev = pool.submit(_do_review) if need_review else None
                    fut_adv = pool.submit(_do_adv) if need_adv else None
                    if fut_rev is not None:
                        rev_res = fut_rev.result()
                    if fut_adv is not None:
                        adv_res = fut_adv.result()

                if rev_res is not None:
                    if not rev_res.ok or not rev_res.data:
                        self.gh.set_commit_status(
                            repo_cfg.name, head_sha, "agent/review", "error", f"{rev_label} runner error"
                        )
                        raise RuntimeError(f"Reviewer failed: {rev_res.error} (log: {rev_res.log_path})")
                    review_data = rev_res.data
                    rev_verdict = str(review_data.get("verdict"))
                    self.db.update_pr(
                        repo_cfg.name, pr_number, review_status=rev_verdict, review_json=review_data
                    )
                    self.gh.set_commit_status(
                        repo_cfg.name,
                        head_sha,
                        "agent/review",
                        "success" if rev_verdict in _PASS_REVIEW_VERDICTS else "failure",
                        f"{rev_label}: {rev_verdict} ({len(review_data.get('blocking_issues') or [])} blocking)",
                    )
                    self.gh.comment_pr(
                        repo_cfg.name,
                        pr_number,
                        _format_review_comment(review_data, rev_role, head_sha, rev_res.duration_s),
                    )

                if adv_res is not None:
                    if not adv_res.ok or not adv_res.data:
                        log.warning("[%s] Adversarial tester failed (non-fatal): %s", repo_cfg.name, adv_res.error)
                        fallback_adv = {
                            "status": "DEFECTS_FOUND",
                            "summary": f"Adversarial runner error: {adv_res.error}",
                            "baseline_command": repo_cfg.test_command,
                            "baseline_passed": True,
                            "probes_run": [],
                            "confirmed_defects": [],
                            "coverage_gaps": [f"Adversarial stress tester did not complete: {adv_res.error}"],
                        }
                        self.db.update_pr(repo_cfg.name, pr_number, adv_status="ERROR", adv_json=fallback_adv)
                    else:
                        adv_data = adv_res.data
                        self.db.update_pr(
                            repo_cfg.name, pr_number, adv_status=str(adv_data.get("status")), adv_json=adv_data
                        )
                        self.gh.comment_pr(
                            repo_cfg.name,
                            pr_number,
                            _format_adv_comment(adv_data, self.cfg.roles["adversarial_tester"], head_sha, adv_res.duration_s),
                        )

                pr_row = self.db.get_pr(repo_cfg.name, pr_number) or pr_row

            review_data = json.loads(pr_row["review_json"]) if pr_row.get("review_json") else {}
            adv_data = json.loads(pr_row["adv_json"]) if pr_row.get("adv_json") else {}
            critical_adv = [
                d for d in (adv_data.get("confirmed_defects") or []) if d.get("severity") == "CRITICAL"
            ]
            baseline_failed = adv_data.get("baseline_passed") is False

            rev_status = pr_row.get("review_status")
            if rev_status == "REJECT":
                self._reject_pr(
                    repo_cfg,
                    pr_number,
                    head_sha,
                    status_context="agent/review",
                    stage=f"Code Review ({rev_label})",
                    reason=str(review_data.get("reject_reason") or "Rejected by reviewer"),
                    summary=str(review_data.get("summary") or ""),
                )
                return

            if rev_status not in _PASS_REVIEW_VERDICTS or critical_adv or baseline_failed:
                fb_parts = []
                if rev_status not in _PASS_REVIEW_VERDICTS:
                    fb_parts.append(f"Code Review ({rev_label}) requested changes:\n" + json.dumps(review_data, indent=2))
                if critical_adv or baseline_failed:
                    fb_parts.append(f"Adversarial Stress Tester ({adv_label}) confirmed CRITICAL defects / baseline failure:\n" + json.dumps(adv_data if baseline_failed else critical_adv, indent=2))
                if self._run_fixer_and_push(
                    repo_cfg,
                    pr,
                    reason="Review / Critical Adversarial Tester findings",
                    feedback="\n\n".join(fb_parts),
                ):
                    continue
                return

            # Stage 4B: Independent QA Verifier (optional fast_model for tiny docs/tests-only diffs)
            if pr_row.get("qa_status") not in _PASS_QA_VERDICTS:
                self._set_stage_label("pr", repo_cfg.name, pr_number, "stage:needs-qa")
                self.gh.set_commit_status(
                    repo_cfg.name, head_sha, "agent/qa-verifier", "pending", "Independent QA verification running"
                )
                qa_role = self.cfg.roles["qa_verifier"]
                use_fast = bool(
                    qa_role.fast_model
                    and _diff_stats_and_tiny_docs_tests(pr, diff_text, self.cfg.globals.tiny_qa_diff_lines)
                )
                qa_model = qa_role.fast_model if use_fast else qa_role.model
                with self.worktrees.checkout(repo_cfg, f"pr-{pr_number}-qa", head_sha) as qwt:
                    rubrics = _load_quality_rubrics(qwt)
                    rubric_block = f"\n\n{rubrics}\n" if rubrics else ""
                    qa_prompt = (
                        f"Repository: `{repo_cfg.name}`\n"
                        f"PR #{pr_number}: {pr.get('title')} (`{branch}` @ `{head_sha[:12]}`)\n"
                        f"PR body:\n{pr.get('body') or '(empty)'}\n\n"
                        f"{issue_context}"
                        f"{rubric_block}\n"
                        f"Deterministic CI Output:\n```\n{ci_out[:2500]}\n```\n\n"
                        f"Code Review ({rev_label}) JSON:\n```json\n{json.dumps(review_data, indent=2)}\n```\n\n"
                        f"Adversarial Tester ({adv_label}) JSON:\n```json\n{json.dumps(adv_data, indent=2)}\n```\n\n"
                        f"PR Diff:\n```diff\n{diff_text[:45000]}\n```\n\n"
                        "Build the complete AC traceability matrix by verifying actual code and tests in the "
                        "read-only workspace. Adjudicate any non-CRITICAL (HIGH/MEDIUM/LOW) findings from the "
                        "Adversarial Tester against the Acceptance Criteria and base-commit behavior (`origin/"
                        f"{repo_cfg.default_branch}`), then return your strict schema-compliant JSON verdict."
                    )
                    qa_res = self._run_role(
                        "qa_verifier",
                        repo=repo_cfg.name,
                        repo_slug=repo_cfg.slug,
                        item_kind="pr",
                        item_number=pr_number,
                        head_sha=head_sha,
                        cwd=qwt,
                        task_prompt=qa_prompt,
                        model_override=qa_model,
                    )
                if not qa_res.ok or not qa_res.data:
                    self.gh.set_commit_status(
                        repo_cfg.name, head_sha, "agent/qa-verifier", "error", "QA verifier runner error"
                    )
                    raise RuntimeError(f"QA Verifier failed: {qa_res.error} (log: {qa_res.log_path})")
                qa_data = qa_res.data
                qa_verdict = str(qa_data.get("verdict"))
                self.db.update_pr(repo_cfg.name, pr_number, qa_status=qa_verdict, qa_json=qa_data)
                self.gh.set_commit_status(
                    repo_cfg.name,
                    head_sha,
                    "agent/qa-verifier",
                    "success" if qa_verdict in _PASS_QA_VERDICTS else "failure",
                    f"QA ({qa_model}): {qa_verdict}",
                )
                self.gh.comment_pr(
                    repo_cfg.name,
                    pr_number,
                    _format_qa_comment(qa_data, str(qa_model), head_sha, qa_res.duration_s),
                )
                if qa_verdict == "REJECT":
                    self._reject_pr(
                        repo_cfg,
                        pr_number,
                        head_sha,
                        status_context="agent/qa-verifier",
                        stage=f"QA Verifier ({qa_model})",
                        reason=str(qa_data.get("reject_reason") or "Rejected by QA Verifier"),
                        summary=str(qa_data.get("summary") or ""),
                    )
                    return
                if qa_verdict == "BLOCKED":
                    self.db.update_pr(repo_cfg.name, pr_number, state="blocked", last_error=qa_data.get("summary"))
                    self._set_stage_label("pr", repo_cfg.name, pr_number, "stage:blocked")
                    return
                if qa_verdict not in _PASS_QA_VERDICTS:
                    if self._run_fixer_and_push(
                        repo_cfg,
                        pr,
                        reason="QA Verifier FAIL",
                        feedback=json.dumps(qa_data, indent=2),
                    ):
                        continue
                    return
                pr_row = self.db.get_pr(repo_cfg.name, pr_number) or pr_row

            qa_data = json.loads(pr_row["qa_json"]) if pr_row.get("qa_json") else {}

            # Stage 4C: Visual & Usability Critic (optional, triggered by repo_cfg.visual.enabled + trigger_globs)
            visual_data: dict[str, Any] = {}
            matched_ui_files = (
                _pr_matching_globs(pr, repo_cfg.visual.trigger_globs)
                if repo_cfg.visual.enabled and "visual_critic" in self.cfg.roles
                else []
            )
            if matched_ui_files and pr_row.get("visual_status") not in _PASS_VISUAL_VERDICTS:
                vis_role = self.cfg.roles["visual_critic"]
                self.gh.set_commit_status(
                    repo_cfg.name, head_sha, "agent/visual", "pending", "Capturing screenshots and DOM audit"
                )
                art_dir = self.state_dir / "visual" / repo_cfg.slug / f"pr-{pr_number}-{head_sha[:12]}"
                art_dir.mkdir(parents=True, exist_ok=True)
                vcfg = repo_cfg.visual
                before_summary: dict[str, Any] | None = None
                before_shots: list[Path] = []
                if vcfg.compare_base and not vcfg.target_url:
                    with self.worktrees.checkout(repo_cfg, f"pr-{pr_number}-vis-before", f"origin/{repo_cfg.default_branch}") as bwt:
                        before_rep = run_visual_probe(
                            bwt,
                            art_dir,
                            label="before",
                            routes=vcfg.routes,
                            viewports=vcfg.viewports,
                            serve_command=vcfg.serve_command,
                            ready_timeout_s=vcfg.ready_timeout_s,
                            browser_bin=vcfg.browser_bin,
                        )
                    if before_rep.ok:
                        before_summary = before_rep.to_summary_dict()
                        before_shots = [Path(c.screenshot_path) for c in before_rep.captures]
                    else:
                        log.warning("[%s] Visual baseline probe failed (continuing with after-only): %s", repo_cfg.name, before_rep.error)

                with self.worktrees.checkout(repo_cfg, f"pr-{pr_number}-vis-after", head_sha) as vwt:
                    rubrics = _load_quality_rubrics(vwt)
                    after_rep = run_visual_probe(
                        vwt,
                        art_dir,
                        label="after",
                        routes=vcfg.routes,
                        viewports=vcfg.viewports,
                        serve_command=vcfg.serve_command,
                        target_url=vcfg.target_url,
                        ready_timeout_s=vcfg.ready_timeout_s,
                        browser_bin=vcfg.browser_bin,
                    )
                    if not after_rep.ok:
                        self.gh.set_commit_status(
                            repo_cfg.name, head_sha, "agent/visual", "error", "Headless browser visual probe failed"
                        )
                        raise RuntimeError(f"Visual probe failed: {after_rep.error}")
                    after_summary = after_rep.to_summary_dict()
                    after_shots = [Path(c.screenshot_path) for c in after_rep.captures]
                    all_shots = before_shots + after_shots
                    shot_list_md = "\n".join(f"- `{p}`" for p in all_shots)
                    rubric_block = f"\n\n{rubrics}\n" if rubrics else ""
                    before_block = (
                        f"\nBaseline (`before`) DOM Audit JSON:\n```json\n{json.dumps(before_summary, indent=2)[:12000]}\n```\n"
                        if before_summary
                        else "\n(No baseline screenshots captured.)\n"
                    )
                    vis_prompt = (
                        f"Repository: `{repo_cfg.name}`\n"
                        f"PR #{pr_number}: {pr.get('title')} (`{branch}` @ `{head_sha[:12]}`)\n"
                        f"Matched UI files: {', '.join(matched_ui_files[:25])}\n"
                        f"PR body:\n{pr.get('body') or '(empty)'}\n\n"
                        f"{issue_context}"
                        f"{rubric_block}\n"
                        f"Screenshots to inspect via `read_file`:\n{shot_list_md}\n\n"
                        f"PR (`after`) DOM Audit JSON:\n```json\n{json.dumps(after_summary, indent=2)[:16000]}\n```\n"
                        f"{before_block}\n"
                        f"PR Diff excerpt:\n```diff\n{diff_text[:25000]}\n```\n\n"
                        "Open every screenshot listed above with `read_file`, cross-check against the DOM audit JSON "
                        "and DESIGN_RUBRIC.md (if present), and emit your strict JSON verdict."
                    )
                    vis_res = self._run_role(
                        "visual_critic",
                        repo=repo_cfg.name,
                        repo_slug=repo_cfg.slug,
                        item_kind="pr",
                        item_number=pr_number,
                        head_sha=head_sha,
                        cwd=vwt,
                        task_prompt=vis_prompt,
                        extra_dirs=[art_dir],
                        attachments=all_shots,
                    )
                if not vis_res.ok or not vis_res.data:
                    self.gh.set_commit_status(
                        repo_cfg.name, head_sha, "agent/visual", "error", "Visual critic runner error"
                    )
                    raise RuntimeError(f"Visual Critic failed: {vis_res.error} (log: {vis_res.log_path})")
                visual_data = vis_res.data
                vis_verdict = str(visual_data.get("verdict"))
                self.db.update_pr(
                    repo_cfg.name,
                    pr_number,
                    visual_status=vis_verdict,
                    visual_json={"critic": visual_data, "probe": after_summary},
                )
                self.gh.set_commit_status(
                    repo_cfg.name,
                    head_sha,
                    "agent/visual",
                    "success" if vis_verdict in _PASS_VISUAL_VERDICTS else "failure",
                    f"Visual ({vis_role.model}): {vis_verdict} ({len(visual_data.get('issues') or [])} issues)",
                )
                self.gh.comment_pr(
                    repo_cfg.name,
                    pr_number,
                    _format_visual_comment(visual_data, after_summary, vis_role, head_sha, vis_res.duration_s),
                )
                if vis_verdict == "REJECT":
                    self._reject_pr(
                        repo_cfg,
                        pr_number,
                        head_sha,
                        status_context="agent/visual",
                        stage=f"Visual Critic ({vis_role.model})",
                        reason=str(visual_data.get("reject_reason") or "Rejected by Visual Critic"),
                        summary=str(visual_data.get("summary") or ""),
                    )
                    return
                if vis_verdict not in _PASS_VISUAL_VERDICTS:
                    if self._run_fixer_and_push(
                        repo_cfg,
                        pr,
                        reason="Visual & Usability Critic findings",
                        feedback=json.dumps({"visual_critic": visual_data, "dom_audit": after_summary}, indent=2),
                    ):
                        continue
                    return
                pr_row = self.db.get_pr(repo_cfg.name, pr_number) or pr_row
            elif repo_cfg.visual.enabled and not matched_ui_files and pr_row.get("visual_status") is None:
                self.db.update_pr(repo_cfg.name, pr_number, visual_status="SKIPPED")
            elif pr_row.get("visual_json"):
                parsed_vis = json.loads(pr_row["visual_json"])
                visual_data = parsed_vis.get("critic") if isinstance(parsed_vis, dict) and "critic" in parsed_vis else parsed_vis

            # Stage 5: Free Local Merge Queue & Auto-Merge
            if not repo_cfg.auto_merge:
                self._set_stage_label("pr", repo_cfg.name, pr_number, "stage:ready-to-merge")
                self.db.update_pr(repo_cfg.name, pr_number, state="ready_to_merge")
                return

            # Re-verify remote head SHA hasn't moved before merging
            fresh_pr = self.gh.get_pr(repo_cfg.name, pr_number)
            fresh_labels = _label_names(fresh_pr)
            if fresh_pr.get("state") != "OPEN" or "stage:blocked" in fresh_labels or "agent:ignore" in fresh_labels:
                return
            if str(fresh_pr["headRefOid"]) != head_sha:
                log.info("[%s] PR #%d head moved (%s -> %s); restarting gates", repo_cfg.name, pr_number, head_sha[:12], fresh_pr["headRefOid"][:12])
                continue

            self._set_stage_label("pr", repo_cfg.name, pr_number, "stage:ready-to-merge")
            self.gh.set_commit_status(
                repo_cfg.name, head_sha, "agent/merge-queue", "pending", f"Testing merge onto {repo_cfg.default_branch}"
            )
            with self.worktrees.checkout(
                repo_cfg, f"pr-{pr_number}-mq", f"origin/{repo_cfg.default_branch}"
            ) as mwt:
                merge_proc = self.worktrees.git(mwt, ["merge", "--no-ff", "--no-edit", head_sha], check=False)
                if merge_proc.returncode != 0:
                    self.gh.set_commit_status(
                        repo_cfg.name, head_sha, "agent/merge-queue", "failure", "Merge conflict with default branch"
                    )
                    if self._run_fixer_and_push(
                        repo_cfg,
                        fresh_pr,
                        reason="Merge conflict",
                        feedback=f"{merge_proc.stdout}\n{merge_proc.stderr}",
                        merge_conflict=True,
                    ):
                        continue
                    return

                mq_ok, mq_out = _run_deterministic_ci(
                    repo_cfg,
                    mwt,
                    f"origin/{repo_cfg.default_branch}",
                    "HEAD",
                    allow_meta=allow_meta,
                )
                if not mq_ok:
                    self.gh.set_commit_status(
                        repo_cfg.name, head_sha, "agent/merge-queue", "failure", "Post-merge test suite failed"
                    )
                    if self._run_fixer_and_push(
                        repo_cfg,
                        fresh_pr,
                        reason="Merge queue test failure",
                        feedback=mq_out,
                    ):
                        continue
                    return

            self.gh.set_commit_status(
                repo_cfg.name, head_sha, "agent/merge-queue", "success", "Merge queue tests passed"
            )
            subject = f"{fresh_pr.get('title')} (#{pr_number})"
            self.gh.merge_pr_squash(
                repo_cfg.name,
                pr_number,
                subject=subject,
                body=f"Auto-merged by gh-agent-orch after CI + {rev_label} + {adv_label} + QA Verifier passed on {head_sha[:12]}.",
            )
            self.db.update_pr(repo_cfg.name, pr_number, merge_status="merged", state="merged")
            if issue_num is not None:
                self.db.upsert_issue(repo_cfg.name, issue_num, state="closed", pr_number=pr_number)

            # Open backlog follow-up issues from ACCEPT_WITH_FOLLOWUPS verdicts
            follow_up_items: list[dict[str, Any]] = []
            for src_name, src_data in (
                ("reviewer", review_data),
                ("qa_verifier", qa_data),
                ("visual_critic", visual_data),
            ):
                if isinstance(src_data, dict):
                    for fi in src_data.get("follow_up_issues") or []:
                        if isinstance(fi, dict):
                            follow_up_items.append({**fi, "_source": src_name})
            created_followups = (
                self._create_follow_up_issues(repo_cfg, pr_number, follow_up_items)
                if follow_up_items
                else []
            )
            fu_line = (
                "\n- **Follow-up issues created:** " + ", ".join(created_followups)
                if created_followups
                else ""
            )
            vis_gate = f", `agent/visual` {pr_row.get('visual_status')}" if pr_row.get("visual_status") in _PASS_VISUAL_VERDICTS else ""
            synced, sync_msg = self.worktrees.sync_local_checkout(repo_cfg)
            self.gh.comment_pr(
                repo_cfg.name,
                pr_number,
                f"### Auto-Merged (Squash)\n"
                f"- **Verified HEAD:** `{head_sha[:12]}`\n"
                f"- **Gates:** `agent/ci` success, `agent/review` {rev_status}, `agent/qa-verifier` {qa_data.get('verdict') or pr_row.get('qa_status')}{vis_gate}, `agent/merge-queue` success\n"
                f"- **Local checkout sync:** `{synced}` ({sync_msg})"
                f"{fu_line}",
            )
            log.info("[%s] PR #%d merged cleanly (local sync=%s: %s)", repo_cfg.name, pr_number, synced, sync_msg)
            return
