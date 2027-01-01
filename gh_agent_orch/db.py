"""SQLite WAL state store for gh-agent-orch."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS http_cache (
    url TEXT PRIMARY KEY,
    etag TEXT NOT NULL,
    body TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS issues (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    state TEXT NOT NULL,
    pr_number INTEGER,
    branch TEXT,
    last_error TEXT,
    brief_json TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo, number)
);

CREATE TABLE IF NOT EXISTS prs (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    branch TEXT,
    issue_number INTEGER,
    fix_round INTEGER NOT NULL DEFAULT 0,
    ci_status TEXT,
    review_status TEXT,
    review_json TEXT,
    adv_status TEXT,
    adv_json TEXT,
    qa_status TEXT,
    qa_json TEXT,
    visual_status TEXT,
    visual_json TEXT,
    merge_status TEXT,
    state TEXT NOT NULL DEFAULT 'open',
    last_error TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo, number)
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo TEXT NOT NULL,
    item_kind TEXT NOT NULL,
    item_number INTEGER NOT NULL,
    head_sha TEXT,
    role TEXT NOT NULL,
    runner TEXT NOT NULL,
    model TEXT NOT NULL,
    effort TEXT,
    status TEXT NOT NULL,
    duration_s REAL,
    log_path TEXT,
    summary TEXT,
    created_at REAL NOT NULL
);
"""


class StateDB:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.executescript(SCHEMA_SQL)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(prs)").fetchall()}
        for col, col_type in (("visual_status", "TEXT"), ("visual_json", "TEXT")):
            if col not in cols:
                self._conn.execute(f"ALTER TABLE prs ADD COLUMN {col} {col_type}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- HTTP ETag Cache ---
    def get_http_cache(self, url: str) -> tuple[str, str] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT etag, body FROM http_cache WHERE url = ?", (url,)
            ).fetchone()
            return (str(row["etag"]), str(row["body"])) if row else None

    def set_http_cache(self, url: str, etag: str, body: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO http_cache (url, etag, body, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET etag=excluded.etag, body=excluded.body, updated_at=excluded.updated_at
                """,
                (url, etag, body, time.time()),
            )
            self._conn.commit()

    # --- Issues ---
    def get_issue(self, repo: str, number: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM issues WHERE repo = ? AND number = ?", (repo, number)
            ).fetchone()
            return dict(row) if row else None

    def upsert_issue(
        self,
        repo: str,
        number: int,
        *,
        state: str,
        pr_number: int | None = None,
        branch: str | None = None,
        last_error: str | None = None,
        brief: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        brief_json = json.dumps(brief) if brief is not None else None
        with self._lock:
            existing = self._conn.execute(
                "SELECT pr_number, branch, brief_json FROM issues WHERE repo = ? AND number = ?",
                (repo, number),
            ).fetchone()
            if existing:
                pr_number = pr_number if pr_number is not None else existing["pr_number"]
                branch = branch if branch is not None else existing["branch"]
                brief_json = brief_json if brief_json is not None else existing["brief_json"]
            self._conn.execute(
                """
                INSERT INTO issues (repo, number, state, pr_number, branch, last_error, brief_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, number) DO UPDATE SET
                    state=excluded.state,
                    pr_number=excluded.pr_number,
                    branch=excluded.branch,
                    last_error=excluded.last_error,
                    brief_json=excluded.brief_json,
                    updated_at=excluded.updated_at
                """,
                (repo, number, state, pr_number, branch, last_error, brief_json, now),
            )
            self._conn.commit()

    # --- PRs ---
    def get_pr(self, repo: str, number: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM prs WHERE repo = ? AND number = ?", (repo, number)
            ).fetchone()
            return dict(row) if row else None

    def ensure_pr_for_sha(
        self,
        repo: str,
        number: int,
        head_sha: str,
        *,
        branch: str | None = None,
        issue_number: int | None = None,
    ) -> dict[str, Any]:
        """Return PR row; if head_sha changed, reset all gate verdicts while preserving fix_round."""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM prs WHERE repo = ? AND number = ?", (repo, number)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO prs (repo, number, head_sha, branch, issue_number, fix_round, state, updated_at)
                    VALUES (?, ?, ?, ?, ?, 0, 'open', ?)
                    """,
                    (repo, number, head_sha, branch, issue_number, now),
                )
                self._conn.commit()
            elif row["head_sha"] != head_sha:
                self._conn.execute(
                    """
                    UPDATE prs SET
                        head_sha = ?,
                        branch = COALESCE(?, branch),
                        issue_number = COALESCE(?, issue_number),
                        ci_status = NULL,
                        review_status = NULL,
                        review_json = NULL,
                        adv_status = NULL,
                        adv_json = NULL,
                        qa_status = NULL,
                        qa_json = NULL,
                        visual_status = NULL,
                        visual_json = NULL,
                        merge_status = NULL,
                        state = 'open',
                        last_error = NULL,
                        updated_at = ?
                    WHERE repo = ? AND number = ?
                    """,
                    (head_sha, branch, issue_number, now, repo, number),
                )
                self._conn.commit()
            elif (branch and row["branch"] != branch) or (
                issue_number is not None and row["issue_number"] != issue_number
            ):
                self._conn.execute(
                    """
                    UPDATE prs SET
                        branch = COALESCE(?, branch),
                        issue_number = COALESCE(?, issue_number),
                        updated_at = ?
                    WHERE repo = ? AND number = ?
                    """,
                    (branch, issue_number, now, repo, number),
                )
                self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM prs WHERE repo = ? AND number = ?", (repo, number)
            ).fetchone()
            assert updated is not None
            return dict(updated)

    def update_pr(self, repo: str, number: int, **fields: Any) -> None:
        allowed = {
            "head_sha",
            "branch",
            "issue_number",
            "fix_round",
            "ci_status",
            "review_status",
            "review_json",
            "adv_status",
            "adv_json",
            "qa_status",
            "qa_json",
            "visual_status",
            "visual_json",
            "merge_status",
            "state",
            "last_error",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                raise ValueError(f"Unsupported PR column: {k}")
            if k.endswith("_json") and v is not None and not isinstance(v, str):
                updates[k] = json.dumps(v)
            else:
                updates[k] = v
        if not updates:
            return
        updates["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [repo, number]
        with self._lock:
            self._conn.execute(
                f"UPDATE prs SET {cols} WHERE repo = ? AND number = ?",
                params,
            )
            self._conn.commit()

    def increment_pr_fix_round(self, repo: str, number: int) -> int:
        with self._lock:
            self._conn.execute(
                "UPDATE prs SET fix_round = fix_round + 1, updated_at = ? WHERE repo = ? AND number = ?",
                (time.time(), repo, number),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT fix_round FROM prs WHERE repo = ? AND number = ?", (repo, number)
            ).fetchone()
            return int(row["fix_round"]) if row else 0

    # --- Runs ---
    def record_run(
        self,
        *,
        repo: str,
        item_kind: str,
        item_number: int,
        head_sha: str | None,
        role: str,
        runner: str,
        model: str,
        effort: str | None,
        status: str,
        duration_s: float,
        log_path: str | None,
        summary: str | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO runs (
                    repo, item_kind, item_number, head_sha, role, runner, model, effort,
                    status, duration_s, log_path, summary, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    repo,
                    item_kind,
                    item_number,
                    head_sha,
                    role,
                    runner,
                    model,
                    effort,
                    status,
                    duration_s,
                    log_path,
                    (summary or "")[:1000],
                    time.time(),
                ),
            )
            self._conn.commit()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            issues = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT repo, number, state, pr_number, branch, last_error, updated_at FROM issues ORDER BY updated_at DESC LIMIT 20"
                ).fetchall()
            ]
            prs = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT repo, number, head_sha, branch, issue_number, fix_round,
                           ci_status, review_status, adv_status, qa_status, visual_status, merge_status,
                           state, last_error, updated_at
                    FROM prs ORDER BY updated_at DESC LIMIT 20
                    """
                ).fetchall()
            ]
            runs = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT repo, item_kind, item_number, role, runner, model, effort,
                           status, duration_s, log_path, summary, created_at
                    FROM runs ORDER BY id DESC LIMIT 25
                    """
                ).fetchall()
            ]
            return {"issues": issues, "prs": prs, "runs": runs}
