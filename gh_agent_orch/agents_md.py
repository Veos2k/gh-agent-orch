"""Render and idempotently upsert standard AGENTS.md guidelines for managed repos."""

from __future__ import annotations

from pathlib import Path
import re

from .config import RepoConfig

START_MARKER = "<!-- gh-agent-orch:start -->"
END_MARKER = "<!-- gh-agent-orch:end -->"
_MARKER_RE = re.compile(
    re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER),
    re.DOTALL,
)


def render_agents_md(base_dir: Path, repo_cfg: RepoConfig) -> str:
    tmpl_path = base_dir / "templates" / "AGENTS.md"
    template = tmpl_path.read_text(encoding="utf-8").strip()
    test_cmd = repo_cfg.test_command.strip() or "# Run the repository's test suite"
    return (
        template.replace("{repo_name}", repo_cfg.name)
        .replace("{default_branch}", repo_cfg.default_branch)
        .replace("{test_command}", test_cmd)
        + "\n"
    )


def upsert_agents_md(target_dir: Path, block: str) -> tuple[Path, bool]:
    """Create or idempotently update AGENTS.md inside target_dir.

    Returns (agents_md_path, changed).
    """
    path = target_dir / "AGENTS.md"
    normalized_block = block.strip() + "\n"
    if not path.exists():
        path.write_text(normalized_block, encoding="utf-8")
        return path, True

    existing = path.read_text(encoding="utf-8")
    if _MARKER_RE.search(existing):
        updated = _MARKER_RE.sub(lambda _m: normalized_block.rstrip("\n"), existing, count=1)
        if not updated.endswith("\n"):
            updated += "\n"
        if updated == existing:
            return path, False
        path.write_text(updated, encoding="utf-8")
        return path, True

    sep = "\n\n" if existing.strip() else ""
    updated = existing.rstrip() + sep + normalized_block
    path.write_text(updated, encoding="utf-8")
    return path, True
