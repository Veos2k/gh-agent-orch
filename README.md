# `gh-agent-orch` — Zero-Human Multi-Agent GitHub Workflow

A portable, zero-dependency (Python 3.11+ stdlib) local orchestrator that turns **GitHub Free ($0)** private or public repositories into a **0-human-in-the-loop** multi-agent software team.

Any AI agent reading this page has everything required to install `gh-agent-orch` on its own machine, configure its model roster, onboard repositories, and keep the workflow synced from this repo.

---

## Why This Works on GitHub Free ($0)

GitHub Free does not provide server-side Rulesets or Branch Protection on private repositories. `gh-agent-orch` enforces the same discipline locally using free GitHub primitives (`gh` CLI, PRs, Issues, Labels, Comments, and Commit Statuses):

- **ETag Conditional Polling**: Polls every `15s` with `If-None-Match` (`304 Not Modified` consumes **0** API quota), plus a local Unix socket (`poke.sock`) for instant `<1s` wakeups.
- **Orchestrator-Enforced Merge Gate**: Worker agents never run `gh pr merge`. Only the orchestrator merges—strictly after exact-SHA verification of CI, Code Review, Adversarial Testing, QA Verification, and Protected-Path checks.
- **Free Local Merge Queue**: Right before merging, the orchestrator merges the latest `origin/<default_branch>` in a temporary `git worktree`, re-runs `test_command`, squash-merges via `gh pr merge --squash --delete-branch`, and fast-forwards a clean local checkout.
- **2-Tier QA Adjudication & Rich Verdicts**: Parallel Code Review + Adversarial Testing run after CI. Gates support `APPROVE`/`PASS`, `ACCEPT_WITH_FOLLOWUPS` (auto-files deduplicated `backlog` issues on merge), `REQUEST_CHANGES`/`FAIL` (routes back to Coder), and `REJECT` (immediately closes unmergeable or `SPLIT_REQUIRED` PRs with `stage:rejected` without wasting fix rounds). Non-`CRITICAL` adversarial findings are adjudicated by the independent QA Verifier against ACs, `QUALITY_BAR.md`, `DESIGN_RUBRIC.md`, and base-commit behavior.
- **Zero-Dependency Visual & Usability Critic (Stage 4C, opt-in)**: For UI-bearing repos (`[repos.visual] enabled = true`), PRs matching `trigger_globs` launch headless Chrome/Chromium via raw stdlib CDP (no Playwright/npm required), run automated DOM/layout audits (horizontal overflow, broken images, overlapping interactive elements, clipped text, offscreen controls, misaligned toolbar siblings, console/page errors), capture `before`/`after` PNG screenshots, and feed them to a multimodal Vision Critic (`gh-visual-critic`).
- **Protected Quality Rubrics**: `QUALITY_BAR.md` and `DESIGN_RUBRIC.md` are protected by default (`allow-meta-change` required to modify), preventing PRs from lowering their own bar.
- **Cloud & Naive-Agent Safe**: `gh-agent-orch init-agents-md --repo <owner/repo> --pr` commits a marker-delimited `AGENTS.md` directly to GitHub (not local-only hooks), so freshly spawned local, remote, or cloud-hosted agents automatically know to work on a feature branch and open a PR.

---

## Pipeline Architecture

```text
Issue labeled `agent:todo`                Direct PR (from any human, local, or cloud agent)
          │                                                    │
          ▼                                                    │
 [0. Explorer]  (read-only, grounded ACs + TDD plan)           │
          │                                                    │
          ▼                                                    │
 [1. Coder]     (isolated branch worktree, commits + pushes)   │
          │                                                    │
          └──────────────────────► ┌───────────────────────────┘
                                   ▼
                         [2. Local CI]  (protected paths + py_compile + test_command)
                                   │ (fail -> Fixer loop, max N rounds)
                 ┌─────────────────┴─────────────────┐
                 ▼ (parallel)                        ▼ (parallel)
       [3. Code Reviewer]                  [4A. Adversarial Tester]
       (read-only, zero nitpicks,          (disposable worktree, /tmp
        strict JSON verdict)                probes & fuzzing)
                 └─────────────────┬─────────────────┘
                                   │ (REQUEST_CHANGES / CRITICAL / baseline fail -> Fixer)
                                   ▼
                         [4B. Independent QA Verifier]
                         (read-only, AC traceability matrix,
                          adjudicates non-CRITICAL findings)
                                   │ (FAIL -> Fixer, REJECT -> close, BLOCKED -> stage:blocked)
                                   ▼
                         [4C. Visual & Usability Critic]  (opt-in for UI repos)
                         (headless Chrome CDP DOM audit + before/after PNGs
                          -> multimodal Vision Critic)
                                   │ (REQUEST_CHANGES -> Fixer, REJECT -> close)
                                   ▼
                         [5. Free Local Merge Queue]
                         (merge latest default branch, re-run tests,
                          squash-merge, delete branch, sync local checkout,
                          file backlog follow-up issues)
```

---

## Autonomous Agent Setup Protocol

If you are an AI agent asked to set up this workflow on a machine, follow these steps exactly:

### 1. Check Prerequisites
- `python3` (3.11+ — uses stdlib `tomllib`, zero `pip` packages needed)
- `git`
- `gh` CLI authenticated (`gh auth status`) with `repo` scope
- At least one headless agent CLI installed and authenticated:
  - `agy` (Antigravity CLI) and/or
  - `prime-agent` (supports local OpenAI-compatible inference servers plus cloud APIs)

### 2. Clone & Install
```bash
git clone https://github.com/Veos2k/gh-agent-orch.git
cd gh-agent-orch
./install.sh
```
`./install.sh` is idempotent and:
- Installs `~/.local/bin/gh-agent-orch`
- Symlinks `agents/*.md` → `~/.gemini/config/agents/`
- Symlinks `skills/gh-agent-orch` → `~/.gemini/config/skills/gh-agent-orch`
- Copies `config.example.toml` → `config.toml` *(only if `config.toml` does not exist; `config.toml` is gitignored)*
- Installs `~/.config/systemd/user/gh-agent-orch.service` *(on systemd Linux hosts)*

### 3. Verify Unit Tests
```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

### 4. Configure Models & Target Repos in `config.toml`
Inspect what models exist on the host (`agy models` and/or `prime-agent model list`), then edit `config.toml` (never commit `config.toml`):
- **Hybrid local + cloud (default template)**:
  - `explorer` & `adversarial_tester` → token-heavy work on a free local LLM via `prime-agent` (`local/local`, `effort = "max"`).
  - `coder` → `agy` orchestrator (`--agent gh-coder`, `mode = "accept-edits"`).
  - `reviewer` → different model family via `prime-agent` (`effort = "high"`, zero-nitpick cross-model review).
  - `qa_verifier` → `agy` (`--agent gh-qa-verifier`, `mode = "plan"`, `sandbox = true`, with optional `fast_model` for tiny docs/tests-only diffs).
  - `visual_critic` *(optional, only runs when `[repos.visual] enabled = true`)* → `agy` (`--agent gh-visual-critic`, `mode = "plan"`, `sandbox = true`, multimodal screenshot inspection via `--add-dir`; also supports `prime-agent` via `@file` attachments).
- **Single-runner mode**: Every role can be switched to `runner = "agy"` or `runner = "prime-agent"` purely via `config.toml`.
- Add one `[[repos]]` block per managed repository:
  ```toml
  [[repos]]
  name = "owner/my-repo"
  local_path = "/abs/path/to/my-repo"
  default_branch = "main" # or "master"
  test_command = "pytest -q"
  worktree_symlinks = [] # optional gitignored dirs needed in worktrees (never deleted)
  protected_globs = [".github/workflows/**", ".gh-agent.toml", "AGENTS.md", "QUALITY_BAR.md", "DESIGN_RUBRIC.md"]
  auto_merge = true
  sync_local_checkout = true

  # Optional: enable Stage 4C Visual & Usability Critic for UI-bearing repos.
  # [repos.visual]
  # enabled = true
  # trigger_globs = ["**/*.html", "**/*.css", "**/*.js", "**/*.jsx", "**/*.ts", "**/*.tsx", "templates/**", "static/**"]
  # serve_command = "python3 -m http.server {port} --directory dist"  # omit for static root
  # routes = ["/"]
  # viewports = [[1280, 800], [390, 844]]
  # compare_base = true
  ```

### 5. Onboard Each Target Repository
```bash
gh-agent-orch init-labels --repo owner/my-repo
gh-agent-orch init-agents-md --repo owner/my-repo --pr
```
`init-agents-md --pr` opens a PR labeled `allow-meta-change` adding the canonical `AGENTS.md` to GitHub (marker-delimited so existing repo instructions are preserved).

### 6. Start the Daemon & Run a Pilot
```bash
# systemd Linux
systemctl --user enable --now gh-agent-orch.service
systemctl --user is-active gh-agent-orch.service

# Non-systemd fallback
gh-agent-orch daemon
```
Check status at any time:
```bash
gh-agent-orch status
journalctl --user -u gh-agent-orch.service -f
```
Once running, the `AGENTS.md` PR (or a small test issue created via `gh-agent-orch issue --repo owner/my-repo --title "..." --body "..."`) exercises the full autonomous pipeline end-to-end.

---

## Repository Contents

| Path | Purpose |
| :--- | :--- |
| [`config.example.toml`](config.example.toml) | Portable template config (roles, timeouts, `[[repos]]`) |
| [`install.sh`](install.sh) | Idempotent CLI, agent, skill symlink, and systemd installer |
| [`skills/gh-agent-orch/SKILL.md`](skills/gh-agent-orch/SKILL.md) | `agy` skill for onboarding, operating, and debugging repos |
| [`agents/`](agents/) | Custom `agy` agent definitions (`gh-coder.md`, `gh-qa-verifier.md`, `gh-visual-critic.md`) |
| [`prompts/`](prompts/) | Role system prompts (`explorer`, `coder`, `reviewer`, `adversarial_tester`, `qa_verifier`, `visual_critic`) |
| [`schemas/`](schemas/) | Strict JSON schemas enforcing machine-readable verdicts |
| [`templates/`](templates/) | Standard GitHub `AGENTS.md` and `DESIGN_RUBRIC.md` templates for managed repos |
| [`gh_agent_orch/`](gh_agent_orch/) | Orchestrator package (`cli`, `daemon`, `pipeline`, `runners`, `visual_probe`, `worktree`, `github`, `db`, `agents_md`, `config`) |
| [`tests/`](tests/) | Offline unit tests (`test_orchestrator.py`) + live headless Chrome CDP integration test (`test_visual_probe.py`) |

---

## Daily CLI Commands

```bash
# Onboard or refresh a repo's GitHub AGENTS.md via PR
gh-agent-orch init-agents-md --repo owner/repo --pr

# Initialize required workflow labels on a repo
gh-agent-orch init-labels --repo owner/repo

# File an autonomous Issue -> PR -> Review -> Adversarial QA -> Merge task
gh-agent-orch issue --repo owner/repo --title "..." --body "..."

# Inspect pipeline state & recent agent runs
gh-agent-orch status
gh-agent-orch status --json

# Wake the daemon immediately after pushing a PR or adding labels
gh-agent-orch poke

# Run one synchronous poll/dispatch cycle
gh-agent-orch run-once --repo owner/repo
```

---

## Label State Machine

| Label | Meaning |
| :--- | :--- |
| `agent:todo` | Triggers Issue → PR automation (removed when claimed) |
| `agent:ignore` | Excludes an issue or PR from automation |
| `allow-meta-change` | Allows editing `protected_globs` or deleting files under `tests/` |
| `stage:in-progress` | Explorer or Coder actively running |
| `stage:needs-info` | Issue marked unactionable by Explorer |
| `stage:pr-open` | PR opened for an issue |
| `stage:needs-review` | Waiting on CI, Reviewer, and Adversarial Tester |
| `stage:changes-requested` | Fix round dispatched back to Coder |
| `stage:needs-qa` | Waiting on Independent QA Verifier |
| `stage:ready-to-merge` | All gates green; running local merge queue |
| `stage:rejected` | PR closed automatically by Reviewer, QA Verifier, or Visual Critic |
| `stage:blocked` | Retry cap hit or unrecoverable error; halted safely |
| `backlog` | Follow-up issue opened automatically from `ACCEPT_WITH_FOLLOWUPS` |

---

## Built-In Safety Guardrails

- **Exact SHA binding**: Any new push invalidates previous CI, Review, Adversarial, and QA verdicts while preserving `fix_round`.
- **Hard retry cap**: Stops and labels `stage:blocked` after `max_fix_rounds` (default `3`).
- **Isolated `git worktree` per job**: Primary checkout is never mutated during agent runs; `worktree_symlinks` are added to `.git/info/exclude` and unlinked *before* worktree removal so symlink targets are never touched.
- **Protected-path enforcement**: Blocks unauthorized edits to `.github/workflows/**`, `.gh-agent.toml`, `AGENTS.md`, or deletions under `tests/`.
- **Clean runner isolation**: `prime-agent` runs with an isolated config dir (empty `mcpServers`, `HINDSIGHT_DISABLED=1`, compacted NDJSON logs) so desktop/memory MCPs don't leak into automated review or test runs.
- **Transient retry**: `agy` calls retry once on timeout or transient network/unavailable errors.

---

## Updating & Improving This Repo

Because `./install.sh` symlinks `agents/` and `skills/gh-agent-orch` directly from your checkout, pulling updates updates your installed CLI, skill, custom agents, prompts, and schemas in place:

```bash
git pull
PYTHONPATH=. python3 -m unittest discover -s tests -v
systemctl --user restart gh-agent-orch.service
```

Contribute improvements via feature branches and Pull Requests (never commit your local `config.toml` or machine-specific paths). See [`AGENTS.md`](AGENTS.md).

## License

[MIT](LICENSE)
