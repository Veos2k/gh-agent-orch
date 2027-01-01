<!-- gh-agent-orch:start -->
# Autonomous GitHub Workflow (`{repo_name}`)

This repository is autonomously maintained via Pull Requests. Whether you are running locally or in a cloud/remote environment, follow these rules:

1. **Never commit or push directly to `{default_branch}`.** Always create a feature branch off `origin/{default_branch}` (e.g. `feat/<slug>` or `fix/<slug>`).
2. **Keep changes minimal, scoped, and tested.** When available in your environment, run the repository's verification command before pushing:
   ```bash
   {test_command}
   ```
3. **Submit changes by opening a Pull Request targeting `{default_branch}`** with a concise summary, explicit acceptance criteria (or `Closes #<issue>`), and what you verified.
4. **Do NOT merge your own Pull Request**, do NOT weaken/delete existing tests, and do NOT modify protected governance/CI files (`.github/workflows/**`, `.gh-agent.toml`, `AGENTS.md`, `QUALITY_BAR.md`, `DESIGN_RUBRIC.md`) unless explicitly authorized.
5. **Everything after PR creation is automatic:** once a non-draft PR is open, automated CI, cross-model code review, adversarial testing, QA verification, visual/usability checks (when configured), and squash-merge into `{default_branch}` run without human intervention. If review or QA requests changes, push fixes to the same PR branch.
6. **Check for rejected PRs and report back to the user:** When following up on PRs you submitted (or before wrapping up), check whether any PR was labeled `stage:rejected` or closed by an automated quality gate. If rejected, read the rejection comment and report back to the user **what** was rejected, **why** it was rejected, and a concrete **suggestion for how to fix or split it**.
<!-- gh-agent-orch:end -->
