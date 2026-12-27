## Summary
<!-- Describe what changed and why in 1-3 concise bullets. -->

## Type of Change (Conventional Commit)
- [ ] `feat:` backward-compatible new feature
- [ ] `fix:` backward-compatible bug fix
- [ ] `refactor:` code structure change without changing behavior
- [ ] `docs:` / `chore:` / `test:` / `ci:` maintenance

## Pre-Merge Checklist
- [ ] PR title follows Conventional Commits (`type(scope): description`).
- [ ] All unit tests are **100% offline & deterministic** (mocked exchange/network).
- [ ] `ruff`, `mypy --strict`, `pytest` (`>=80%` branch coverage), and `pip-audit` are green.
- [ ] If `pyproject.toml` dependencies or `version` changed, `uv.lock` is updated in this PR.
- [ ] No hardcoded secrets, API keys, or `.env` files committed.
- [ ] New/updated env vars are documented in `.env.example`.