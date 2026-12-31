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
5. **Do not weaken or delete existing tests**, and do not modify protected governance files (`.github/workflows/**`, `AGENTS.md`) unless explicitly authorized.
<!-- gh-agent-orch:end -->
