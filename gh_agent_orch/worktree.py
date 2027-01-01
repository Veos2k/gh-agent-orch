"""Isolated git worktree lifecycle, safe symlink handling, and protected-path audit."""

from __future__ import annotations

from contextlib import contextmanager
import fnmatch
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Iterator

from .config import RepoConfig


def _git(cwd: Path, args: list[str], *, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )


def match_glob(path: str, pattern: str) -> bool:
    """Match repo-relative path against glob patterns including leading/trailing '**'."""
    norm_path = path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    if fnmatch.fnmatch(norm_path, norm_pat):
        return True
    if norm_pat.startswith("**/"):
        sub_pat = norm_pat[3:]
        if fnmatch.fnmatch(norm_path, sub_pat):
            return True
        parts = norm_path.split("/")
        for i in range(1, len(parts)):
            if fnmatch.fnmatch("/".join(parts[i:]), sub_pat):
                return True
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    return False


_match_glob = match_glob


def check_protected_paths(
    wt_path: Path,
    base_ref: str,
    head_ref: str,
    protected_globs: tuple[str, ...],
    *,
    allow_meta: bool = False,
) -> list[str]:
    """Return list of policy violations between base_ref...head_ref."""
    if allow_meta:
        return []
    proc = _git(wt_path, ["diff", "--name-status", f"{base_ref}...{head_ref}"], check=True)
    violations: list[str] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0]
        paths = parts[1:]
        for p in paths:
            for pat in protected_globs:
                if _match_glob(p, pat):
                    violations.append(f"Modified protected path '{p}' (matches '{pat}')")
            if status.startswith("D") and (p.startswith("tests/") or "/tests/" in p):
                violations.append(f"Deleted test file '{p}' without allow-meta-change label")
    return sorted(set(violations))


class WorktreeManager:
    def __init__(self, state_dir: Path) -> None:
        self.root = state_dir / "worktrees"
        self.root.mkdir(parents=True, exist_ok=True)
        self._repo_locks_guard = threading.Lock()
        self._repo_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, repo_slug: str) -> threading.Lock:
        with self._repo_locks_guard:
            lock = self._repo_locks.get(repo_slug)
            if lock is None:
                lock = threading.Lock()
                self._repo_locks[repo_slug] = lock
            return lock

    def fetch(self, repo_cfg: RepoConfig, *, prune: bool = True) -> None:
        with self._lock_for(repo_cfg.slug):
            args = ["fetch", "origin"]
            if prune:
                args.append("--prune")
            _git(repo_cfg.local_path, args, check=True, timeout=180)

    def _ensure_git_exclude(self, repo_cfg: RepoConfig) -> None:
        """Ensure worktree_symlinks are ignored via .git/info/exclude so symlinks never get committed."""
        if not repo_cfg.worktree_symlinks:
            return
        exclude_path = repo_cfg.local_path / ".git" / "info" / "exclude"
        if not exclude_path.parent.exists():
            return
        existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
        lines = existing.splitlines()
        changed = False
        for rel in repo_cfg.worktree_symlinks:
            entry = "/" + rel.strip("/")
            if entry not in lines and rel.strip("/") not in lines:
                lines.append(entry)
                changed = True
        if changed:
            exclude_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")

    def _attach_symlinks(self, repo_cfg: RepoConfig, wt_path: Path) -> list[Path]:
        self._ensure_git_exclude(repo_cfg)
        created: list[Path] = []
        for rel in repo_cfg.worktree_symlinks:
            src = repo_cfg.local_path / rel
            dst = wt_path / rel
            if not src.exists():
                continue
            if dst.exists() or dst.is_symlink():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(src), str(dst))
            created.append(dst)
        return created

    def _safe_remove(self, repo_cfg: RepoConfig, wt_path: Path, symlinks: list[Path]) -> None:
        # CRITICAL: Always unlink symlinks BEFORE removing worktree so targets are never touched.
        for link in symlinks:
            if link.is_symlink():
                try:
                    link.unlink()
                except FileNotFoundError:
                    pass
        for rel in repo_cfg.worktree_symlinks:
            cand = wt_path / rel
            if cand.is_symlink():
                try:
                    cand.unlink()
                except FileNotFoundError:
                    pass
        with self._lock_for(repo_cfg.slug):
            _git(repo_cfg.local_path, ["worktree", "remove", "--force", str(wt_path)], check=False)
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
            _git(repo_cfg.local_path, ["worktree", "prune"], check=False)

    @contextmanager
    def checkout(
        self,
        repo_cfg: RepoConfig,
        job_id: str,
        ref: str,
        *,
        branch: str | None = None,
        fetch_first: bool = True,
    ) -> Iterator[Path]:
        if fetch_first:
            self.fetch(repo_cfg)
        wt_path = self.root / repo_cfg.slug / job_id
        if wt_path.exists():
            self._safe_remove(repo_cfg, wt_path, [])
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        with self._lock_for(repo_cfg.slug):
            if branch:
                # Reset local branch pointer cleanly to `ref` inside this new worktree.
                _git(repo_cfg.local_path, ["worktree", "add", "--force", "-B", branch, str(wt_path), ref], check=True)
            else:
                _git(repo_cfg.local_path, ["worktree", "add", "--force", "--detach", str(wt_path), ref], check=True)

        symlinks = self._attach_symlinks(repo_cfg, wt_path)
        try:
            yield wt_path
        finally:
            self._safe_remove(repo_cfg, wt_path, symlinks)

    def sync_local_checkout(self, repo_cfg: RepoConfig) -> tuple[bool, str]:
        """Fast-forward local checkout if it is clean and on default_branch."""
        if not repo_cfg.sync_local_checkout:
            return False, "sync disabled"
        with self._lock_for(repo_cfg.slug):
            branch_proc = _git(repo_cfg.local_path, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
            current = branch_proc.stdout.strip()
            if current != repo_cfg.default_branch:
                return False, f"local checkout on '{current}', not '{repo_cfg.default_branch}'"
            status_proc = _git(repo_cfg.local_path, ["status", "--porcelain"], check=False)
            if status_proc.stdout.strip():
                return False, "local checkout has uncommitted changes"
            pull_proc = _git(
                repo_cfg.local_path,
                ["pull", "--ff-only", "origin", repo_cfg.default_branch],
                check=False,
                timeout=120,
            )
            if pull_proc.returncode != 0:
                return False, f"ff-only pull failed: {pull_proc.stderr.strip()}"
            return True, pull_proc.stdout.strip() or "fast-forwarded"

    def git(self, cwd: Path, args: list[str], *, check: bool = True, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        return _git(cwd, args, check=check, timeout=timeout)
