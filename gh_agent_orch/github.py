"""GitHub CLI wrapper with ETag conditional polling."""

from __future__ import annotations

import json
import subprocess
from typing import Any

from .db import StateDB


WORKFLOW_LABELS: list[tuple[str, str, str]] = [
    ("agent:todo", "1d76db", "Ready for autonomous issue-to-PR pipeline"),
    ("agent:ignore", "6a737d", "Excluded from autonomous agent handling"),
    ("allow-meta-change", "d93f0b", "Allows modifying protected workflow/orchestrator paths or deleting tests"),
    ("stage:in-progress", "fbca04", "Agent actively exploring or implementing"),
    ("stage:needs-info", "d876e3", "Issue needs clarification before coding"),
    ("stage:pr-open", "0e8a16", "PR opened for this issue"),
    ("stage:needs-review", "0075ca", "Awaiting deterministic CI and code review"),
    ("stage:changes-requested", "e99695", "Fixes requested by CI, review, or QA"),
    ("stage:needs-qa", "5319e7", "Awaiting independent QA verification"),
    ("stage:ready-to-merge", "0e8a16", "All gates passed; queued for squash merge"),
    ("stage:rejected", "b60205", "PR rejected by quality gates"),
    ("stage:blocked", "b60205", "Automated pipeline halted; requires inspection"),
    ("backlog", "cfd3d7", "Follow-up task filed for accepted PR"),
]


def parse_http_response(raw: str) -> tuple[int, dict[str, str], str]:
    """Parse `gh api -i` output into (status_code, lowercased_headers, body)."""
    sep = "\r\n\r\n" if "\r\n\r\n" in raw else "\n\n"
    if sep not in raw:
        return 0, {}, raw
    header_block, body = raw.split(sep, 1)
    lines = header_block.splitlines()
    status_code = 0
    if lines:
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1].isdigit():
            status_code = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status_code, headers, body


class GitHubClient:
    def __init__(self, db: StateDB, gh_bin: str = "gh") -> None:
        self.db = db
        self.gh_bin = gh_bin

    def _run(self, args: list[str], *, check: bool = True, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.gh_bin, *args],
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
        )

    def api_get_cached(self, endpoint: str) -> tuple[Any, bool]:
        """GET endpoint using ETag If-None-Match. Returns (parsed_json, was_not_modified)."""
        cached = self.db.get_http_cache(endpoint)
        args = ["api", "-i", endpoint]
        if cached is not None:
            etag, _ = cached
            args.extend(["-H", f"If-None-Match: {etag}"])
        proc = self._run(args, check=False)
        status, headers, body = parse_http_response(proc.stdout)
        if status == 304 and cached is not None:
            return json.loads(cached[1]), True
        if status == 200:
            etag = headers.get("etag")
            if etag:
                self.db.set_http_cache(endpoint, etag, body)
            return json.loads(body), False
        # Some gh versions return status 304 message in stderr with exit code 1
        if "304" in (proc.stderr or "") and cached is not None:
            return json.loads(cached[1]), True
        raise RuntimeError(
            f"gh api GET {endpoint} failed (rc={proc.returncode}, status={status}): {proc.stderr.strip() or body[:300]}"
        )

    def init_labels(self, repo: str) -> None:
        for name, color, desc in WORKFLOW_LABELS:
            self._run(
                [
                    "label",
                    "create",
                    "--repo",
                    repo,
                    "--force",
                    name,
                    "--color",
                    color,
                    "--description",
                    desc,
                ],
                check=True,
            )

    def list_todo_issues(self, repo: str) -> tuple[list[dict[str, Any]], bool]:
        endpoint = f"repos/{repo}/issues?state=open&labels=agent:todo&per_page=50"
        data, not_modified = self.api_get_cached(endpoint)
        if not isinstance(data, list):
            return [], not_modified
        # GitHub /issues endpoint also includes PRs; always exclude them.
        issues = [item for item in data if isinstance(item, dict) and "pull_request" not in item]
        return issues, not_modified

    def list_open_prs(self, repo: str) -> tuple[list[dict[str, Any]], bool]:
        endpoint = f"repos/{repo}/pulls?state=open&per_page=50"
        data, not_modified = self.api_get_cached(endpoint)
        return (data if isinstance(data, list) else []), not_modified

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        proc = self._run(
            [
                "issue",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "number,title,body,state,labels,comments,url",
            ]
        )
        return json.loads(proc.stdout)

    def get_pr(self, repo: str, number: int) -> dict[str, Any]:
        proc = self._run(
            [
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "number,title,body,state,isDraft,headRefName,headRefOid,baseRefName,labels,url,files,mergeable,mergeStateStatus",
            ]
        )
        return json.loads(proc.stdout)

    def get_pr_diff(self, repo: str, number: int) -> str:
        proc = self._run(["pr", "diff", str(number), "--repo", repo], timeout=90)
        return proc.stdout

    def create_issue(self, repo: str, title: str, body: str, labels: list[str]) -> dict[str, Any]:
        args = ["issue", "create", "--repo", repo, "--title", title, "--body", body]
        for lbl in labels:
            args.extend(["--label", lbl])
        proc = self._run(args)
        url = proc.stdout.strip().splitlines()[-1]
        num = int(url.rstrip("/").split("/")[-1])
        return {"number": num, "url": url}

    def create_pr(
        self,
        repo: str,
        *,
        base: str,
        head: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        args = [
            "pr",
            "create",
            "--repo",
            repo,
            "--base",
            base,
            "--head",
            head,
            "--title",
            title,
            "--body",
            body,
        ]
        for lbl in labels or []:
            args.extend(["--label", lbl])
        proc = self._run(args)
        url = proc.stdout.strip().splitlines()[-1]
        num = int(url.rstrip("/").split("/")[-1])
        return {"number": num, "url": url}

    def comment_issue(self, repo: str, number: int, body: str) -> None:
        self._run(["issue", "comment", str(number), "--repo", repo, "--body", body])

    def comment_pr(self, repo: str, number: int, body: str) -> None:
        self._run(["pr", "comment", str(number), "--repo", repo, "--body", body])

    def close_pr(self, repo: str, number: int, *, comment: str | None = None) -> None:
        args = ["pr", "close", str(number), "--repo", repo]
        if comment:
            args.extend(["--comment", comment])
        self._run(args)

    def edit_issue_labels(
        self, repo: str, number: int, *, add: list[str] | None = None, remove: list[str] | None = None
    ) -> None:
        args = ["issue", "edit", str(number), "--repo", repo]
        for lbl in add or []:
            args.extend(["--add-label", lbl])
        for lbl in remove or []:
            args.extend(["--remove-label", lbl])
        if add or remove:
            self._run(args)

    def edit_pr_labels(
        self, repo: str, number: int, *, add: list[str] | None = None, remove: list[str] | None = None
    ) -> None:
        args = ["pr", "edit", str(number), "--repo", repo]
        for lbl in add or []:
            args.extend(["--add-label", lbl])
        for lbl in remove or []:
            args.extend(["--remove-label", lbl])
        if add or remove:
            self._run(args)

    def set_commit_status(
        self,
        repo: str,
        sha: str,
        context: str,
        state: str,  # "pending" | "success" | "failure" | "error"
        description: str,
    ) -> None:
        desc = description[:138]
        self._run(
            [
                "api",
                "-X",
                "POST",
                f"repos/{repo}/statuses/{sha}",
                "-f",
                f"state={state}",
                "-f",
                f"context={context}",
                "-f",
                f"description={desc}",
            ],
            check=True,
        )

    def merge_pr_squash(self, repo: str, number: int, subject: str, body: str = "") -> str:
        args = [
            "pr",
            "merge",
            str(number),
            "--repo",
            repo,
            "--squash",
            "--delete-branch",
            "--subject",
            subject,
        ]
        if body:
            args.extend(["--body", body])
        proc = self._run(args, timeout=120)
        return proc.stdout.strip()
