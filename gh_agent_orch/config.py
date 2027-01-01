"""TOML configuration loader for gh-agent-orch."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib
from typing import Any


DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.toml"


@dataclass(frozen=True)
class GlobalConfig:
    poll_interval_s: int = 15
    max_concurrent_jobs: int = 3
    max_fix_rounds: int = 3
    state_dir: Path = Path.home() / ".local/state/gh-agent-orch"
    tiny_qa_diff_lines: int = 40


@dataclass(frozen=True)
class RoleConfig:
    name: str
    runner: str  # "prime-agent" | "agy"
    model: str
    timeout_s: int = 900
    prompt_path: Path | None = None
    schema_path: Path | None = None
    provider: str | None = None
    effort: str | None = None
    agent: str | None = None
    mode: str | None = None
    sandbox: bool = False
    skip_permissions: bool = False
    fast_model: str | None = None


DEFAULT_PROTECTED_GLOBS: tuple[str, ...] = (
    ".github/workflows/**",
    ".gh-agent.toml",
    "AGENTS.md",
    "QUALITY_BAR.md",
    "DESIGN_RUBRIC.md",
)


@dataclass(frozen=True)
class VisualConfig:
    enabled: bool = False
    trigger_globs: tuple[str, ...] = (
        "**/*.html",
        "**/*.css",
        "**/*.scss",
        "**/*.js",
        "**/*.jsx",
        "**/*.ts",
        "**/*.tsx",
        "**/*.vue",
        "**/*.svelte",
        "templates/**",
        "static/**",
        "web/**",
        "ui/**",
    )
    serve_command: str = ""
    target_url: str = ""
    ready_timeout_s: int = 30
    routes: tuple[str, ...] = ("/",)
    viewports: tuple[tuple[int, int], ...] = ((1280, 800), (390, 844))
    browser_bin: str = ""
    compare_base: bool = True


@dataclass(frozen=True)
class RepoConfig:
    name: str  # "owner/repo"
    local_path: Path
    default_branch: str = "main"
    test_command: str = ""
    worktree_symlinks: tuple[str, ...] = field(default_factory=tuple)
    protected_globs: tuple[str, ...] = DEFAULT_PROTECTED_GLOBS
    auto_merge: bool = True
    sync_local_checkout: bool = True
    visual: VisualConfig = field(default_factory=VisualConfig)

    @property
    def slug(self) -> str:
        return self.name.replace("/", "__")

    @property
    def owner_repo(self) -> tuple[str, str]:
        owner, repo = self.name.split("/", 1)
        return owner, repo


@dataclass(frozen=True)
class AppConfig:
    base_dir: Path
    globals: GlobalConfig
    roles: dict[str, RoleConfig]
    repos: list[RepoConfig]


def _resolve_path(raw: str | None, base_dir: Path) -> Path | None:
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (base_dir / p).resolve()


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg_path = Path(path).expanduser().resolve() if path else DEFAULT_CONFIG_PATH
    base_dir = cfg_path.parent
    raw: dict[str, Any] = tomllib.loads(cfg_path.read_text(encoding="utf-8"))

    g_raw = raw.get("global", {})
    globals_cfg = GlobalConfig(
        poll_interval_s=int(g_raw.get("poll_interval_s", 15)),
        max_concurrent_jobs=int(g_raw.get("max_concurrent_jobs", 3)),
        max_fix_rounds=int(g_raw.get("max_fix_rounds", 3)),
        state_dir=Path(g_raw.get("state_dir", "~/.local/state/gh-agent-orch")).expanduser(),
        tiny_qa_diff_lines=int(g_raw.get("tiny_qa_diff_lines", 40)),
    )

    roles: dict[str, RoleConfig] = {}
    for role_name, r_raw in raw.get("roles", {}).items():
        roles[role_name] = RoleConfig(
            name=role_name,
            runner=str(r_raw["runner"]),
            model=str(r_raw["model"]),
            timeout_s=int(r_raw.get("timeout_s", 900)),
            prompt_path=_resolve_path(r_raw.get("prompt"), base_dir),
            schema_path=_resolve_path(r_raw.get("schema"), base_dir),
            provider=r_raw.get("provider"),
            effort=r_raw.get("effort"),
            agent=r_raw.get("agent"),
            mode=r_raw.get("mode"),
            sandbox=bool(r_raw.get("sandbox", False)),
            skip_permissions=bool(r_raw.get("skip_permissions", False)),
            fast_model=r_raw.get("fast_model"),
        )

    repos: list[RepoConfig] = []
    for repo_raw in raw.get("repos", []):
        v_raw = repo_raw.get("visual") or {}
        raw_vps = v_raw.get("viewports")
        if raw_vps:
            viewports = tuple((int(vp[0]), int(vp[1])) for vp in raw_vps)
        else:
            viewports = VisualConfig.viewports
        raw_routes = v_raw.get("routes")
        routes = tuple(str(x) for x in raw_routes) if raw_routes else VisualConfig.routes
        raw_triggers = v_raw.get("trigger_globs")
        trigger_globs = tuple(str(x) for x in raw_triggers) if raw_triggers else VisualConfig.trigger_globs
        visual_cfg = VisualConfig(
            enabled=bool(v_raw.get("enabled", False)),
            trigger_globs=trigger_globs,
            serve_command=str(v_raw.get("serve_command", "")),
            target_url=str(v_raw.get("target_url", "")),
            ready_timeout_s=int(v_raw.get("ready_timeout_s", 30)),
            routes=routes,
            viewports=viewports,
            browser_bin=str(v_raw.get("browser_bin", "")),
            compare_base=bool(v_raw.get("compare_base", True)),
        )
        repos.append(
            RepoConfig(
                name=str(repo_raw["name"]),
                local_path=Path(repo_raw["local_path"]).expanduser().resolve(),
                default_branch=str(repo_raw.get("default_branch", "main")),
                test_command=str(repo_raw.get("test_command", "")),
                worktree_symlinks=tuple(str(x) for x in repo_raw.get("worktree_symlinks", [])),
                protected_globs=tuple(
                    str(x) for x in repo_raw.get("protected_globs", DEFAULT_PROTECTED_GLOBS)
                ),
                auto_merge=bool(repo_raw.get("auto_merge", True)),
                sync_local_checkout=bool(repo_raw.get("sync_local_checkout", True)),
                visual=visual_cfg,
            )
        )

    return AppConfig(base_dir=base_dir, globals=globals_cfg, roles=roles, repos=repos)
