<!-- gh-agent-orch:start -->
# Autonomous GitHub Workflow (`gh-agent-orch`)

This repository is publicly shared so agents can install and evolve the `gh-agent-orch` workflow. Follow these rules on every change:

1. **Never commit `config.toml`, personal paths, private repo names, API keys, or local state/logs.** Edit `config.example.toml` for portable configuration changes.
2. **Never commit or push directly to `main`.** Always create a feature branch off `origin/main` (e.g., `feat/<slug>` or `fix/<slug>`).
3. **Keep changes minimal, portable (Python 3.11+ stdlib only), and tested.** Run the full test suite before pushing:
   ```bash
   PYTHONPATH=. python3 -m unittest discover -s tests -v
   ```
4. **Submit changes via a Pull Request targeting `main`** with a concise summary, acceptance criteria, and test results.
5. **Do not weaken or delete existing tests**, and do not modify protected governance files (`.github/workflows/**`, `AGENTS.md`, `QUALITY_BAR.md`, `DESIGN_RUBRIC.md`) unless explicitly authorized.
6. **Check for rejected PRs and report back to the user:** When following up on PRs you submitted (or before wrapping up), check whether any PR was labeled `stage:rejected` or closed by an automated quality gate. If rejected, read the rejection comment and report back to the user **what** was rejected, **why** it was rejected, and a concrete **suggestion for how to fix or split it**.
<!-- gh-agent-orch:end -->
