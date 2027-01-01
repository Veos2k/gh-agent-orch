---
name: gh-agent-orch
description: >-
  Onboard repositories to, operate, file issues for, and debug the local
  zero-human-in-the-loop multi-agent GitHub workflow (`gh-agent-orch`). Use when
  the user wants to add another GitHub repo to autonomous maintenance, check PR
  pipeline status, trigger/poke the daemon, unblock a PR, or adjust agent roles.
---

# `gh-agent-orch` — Multi-Agent GitHub Workflow

`gh-agent-orch` is a local deterministic orchestrator that enforces a zero-human-in-the-loop Issue & PR pipeline on **GitHub Free ($0)** private or public repos. It uses ETag conditional polling (`304 Not Modified` = 0 API quota) plus an instant Unix-socket wakeup (`poke.sock`).

## Standard Paths

- **CLI wrapper**: `~/.local/bin/gh-agent-orch` (points to the cloned `gh-agent-orch` repo directory)
- **Config (gitignored, machine-local)**: `<repo_dir>/config.toml` (copied from `config.example.toml`)
- **Templates, prompts, schemas**: `<repo_dir>/templates/{AGENTS.md,DESIGN_RUBRIC.md}`, `<repo_dir>/prompts/`, `<repo_dir>/schemas/`
- **Custom `agy` agents** (symlinked by `./install.sh`): `~/.gemini/config/agents/{gh-coder,gh-qa-verifier,gh-visual-critic}.md`
- **systemd user unit** (Linux): `~/.config/systemd/user/gh-agent-orch.service`
- **State DB, worktrees, logs, socket**: `~/.local/state/gh-agent-orch/`

## Pipeline Stages

1. **Stage 0 — Explorer** (`roles.explorer`, read-only): Explores the repo for `agent:todo` issues, writes grounded Acceptance Criteria (`AC1`, `AC2`, ...), file/line map, edge cases, and TDD plan.
2. **Stage 1 — Coder / Fixer** (`roles.coder`, isolated branch worktree): Implements the issue or fixes CI/review/QA findings, runs `test_command`, and commits cleanly.
3. **Stage 2 — Local CI** (deterministic): Protected-path audit (`.github/workflows/**`, `.gh-agent.toml`, `AGENTS.md`), `py_compile`, and repo `test_command`.
4. **Stage 3 — Code Reviewer** (`roles.reviewer`, parallel with 4A, read-only): Proof-based, zero-nitpick review enforcing ACs and `QUALITY_BAR.md`/`DESIGN_RUBRIC.md` (`APPROVE` | `ACCEPT_WITH_FOLLOWUPS` | `REQUEST_CHANGES` | `REJECT`).
5. **Stage 4A — Adversarial Tester** (`roles.adversarial_tester`, parallel with 3, disposable worktree): Writes and runs temporary `/tmp` probes & fuzz tests.
6. **Stage 4B — QA Verifier** (`roles.qa_verifier`, read-only): Builds AC traceability matrix and adjudicates non-`CRITICAL` adversarial findings (`PASS` | `ACCEPT_WITH_FOLLOWUPS` | `FAIL` | `REJECT` | `BLOCKED`).
7. **Stage 4C — Visual & Usability Critic** (`roles.visual_critic`, opt-in when `[repos.visual] enabled = true` and diff matches `trigger_globs`): Runs zero-dependency headless Chrome CDP DOM/layout audits, captures `before`/`after` PNG screenshots, and invokes the multimodal Vision Critic (`PASS` | `ACCEPT_WITH_FOLLOWUPS` | `REQUEST_CHANGES` | `REJECT`).
8. **Stage 5 — Free Local Merge Queue** (deterministic): Merges latest `origin/<default_branch>`, re-runs `test_command`, runs `gh pr merge --squash --delete-branch`, creates deduplicated `backlog` issues for any `ACCEPT_WITH_FOLLOWUPS` items, and fast-forwards the clean local checkout.

`REJECT` closes the PR immediately with `stage:rejected` (no wasted coder fix rounds). Only `REQUEST_CHANGES` from `reviewer`, `CRITICAL` defects from `adversarial_tester`, or failed baseline tests short-circuit back to `coder` before `qa_verifier`.

---

## Onboarding a New Repository

1. **Audit the repository** for secrets, large weights/artifacts, and `.gitignore` hygiene. (Note: trailing-slash rules like `/vendor/` ignore directories only, not symlinks; `gh-agent-orch` automatically adds `worktree_symlinks` to `.git/info/exclude` and unlinks them safely before worktree removal.)
2. **Create or push the GitHub repo**:
   ```bash
   gh repo create <owner>/<repo> --private --source /abs/path/to/repo --remote origin --push
   ```
   Verify the default branch (`main` vs `master`).
3. **Add a `[[repos]]` entry to `<repo_dir>/config.toml`**:
   ```toml
   [[repos]]
   name = "<owner>/<repo>"
   local_path = "/abs/path/to/repo"
   default_branch = "main"
   test_command = "pytest -q"
   worktree_symlinks = []
   protected_globs = [".github/workflows/**", ".gh-agent.toml", "AGENTS.md", "QUALITY_BAR.md", "DESIGN_RUBRIC.md"]
   auto_merge = true
   sync_local_checkout = true

   # Optional for UI-bearing repos (requires Chrome/Chromium on PATH):
   # [repos.visual]
   # enabled = true
   # serve_command = "python3 -m http.server {port} --directory dist"
   # routes = ["/"]
   # viewports = [[1280, 800], [390, 844]]
   # compare_base = true
   ```
4. **Initialize workflow labels**:
   ```bash
   gh-agent-orch init-labels --repo <owner>/<repo>
   ```
5. **Commit standard `AGENTS.md` directly on GitHub (required for remote & cloud agents)**:
   Do **not** rely on local `.git/hooks/` guards — agents may run on other machines or cloud-hosted environments cloning straight from GitHub. Run:
   ```bash
   gh-agent-orch init-agents-md --repo <owner>/<repo> --pr
   ```
   This upserts the marker-delimited rules from `templates/AGENTS.md` (preserving any existing repo docs), opens a PR labeled `allow-meta-change`, and pokes the daemon. `AGENTS.md` is protected in `protected_globs`.
6. **Restart daemon & verify**:
   ```bash
   systemctl --user restart gh-agent-orch.service
   gh-agent-orch status
   ```

---

## Daily CLI Reference

```bash
# Add/update standard GitHub AGENTS.md via PR
gh-agent-orch init-agents-md --repo <owner>/<repo> --pr

# File an autonomous Issue -> PR -> Review -> Adversarial QA -> Merge task
gh-agent-orch issue --repo <owner>/<repo> --title "..." --body "..."

# Inspect pipeline state and recent runs
gh-agent-orch status
gh-agent-orch status --json

# Wake the daemon immediately after pushing a PR or labeling an issue
gh-agent-orch poke

# Run one synchronous poll/dispatch cycle (debugging)
gh-agent-orch run-once --repo <owner>/<repo>

# Tail live daemon logs
journalctl --user -u gh-agent-orch.service -f
```

## Label Controls

- `agent:todo`: Triggers Issue → PR automation (removed when claimed).
- `agent:ignore`: Excludes an issue or PR from the pipeline.
- `allow-meta-change`: Authorizes edits to `protected_globs` or test deletions.
- `stage:*`: Managed automatically (`in-progress`, `needs-info`, `pr-open`, `needs-review`, `changes-requested`, `needs-qa`, `ready-to-merge`, `rejected`, `blocked`). To retry a `stage:blocked` PR after fixing an external cause, remove `stage:blocked` and reset its row in `~/.local/state/gh-agent-orch/state.db`.
- `backlog`: Follow-up issue created automatically from `ACCEPT_WITH_FOLLOWUPS` verdicts after merge.

## Updating `gh-agent-orch` Itself

Because `install.sh` symlinks `skills/gh-agent-orch` and `agents/*.md` directly from the repo, pulling updates (`git pull`) updates the CLI, prompts, schemas, skill, and custom agents in place. Run unit tests (`PYTHONPATH=. python3 -m unittest discover -s tests -v`) and restart `gh-agent-orch.service`.
