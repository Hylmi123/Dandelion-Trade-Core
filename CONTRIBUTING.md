# Contributing to `dandelion-trade-core`

Thank you for helping improve `dandelion-trade-core`! Every contribution must uphold our core engineering and safety rules.

---

## Non-Negotiable Architecture Rules
1. **Zero Generative AI in Execution:** Never introduce LLMs or generative AI into market scanning, indicator evaluation, signal scoring, risk sizing, or order dispatch.
2. **Strict Market Isolation:** Keep execution restricted to **CEX Linear Perpetual Futures** (`USDT`-margined swaps).
3. **Exact `Decimal` Financial Math:** Use `Decimal` (never raw `float`) for prices, quantities, fees, funding cashflows, slippage, and ledger storage (`TEXT` in SQLite, `NUMERIC` in PostgreSQL).
4. **No Hardcoded Secrets:** Never commit `.env` files, API keys, secrets, passphrases, or KEKs.
5. **Focused Modules & Test-Paired Changes:** Aim to keep modules under ~450 LOC and always ship behavioral `pytest` unit tests alongside every feature or bug fix.

---

## Development Setup
```bash
git clone https://github.com/Hylmi123/Dandelion-Trade-Core.git
cd Dandelion-Trade-Core
uv sync --locked --extra dev
```

*(Whenever `pyproject.toml` dependencies or version change, always regenerate `uv.lock` via `uv lock` in the same PR.)*

---

## Required Checks Before Opening a PR
All tests must remain **100% offline and deterministic** (inject `clock`, `sleep`, `rng`, and fake exchange clients):

```bash
uv run ruff check src tests
uv run mypy src
uv run pytest -v --cov=src --cov-report=term-missing --cov-fail-under=80
```

---

## Commit & Pull Request Guidelines
- Use **Conventional Commits** (`feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `ci:`, `build:`, `style:`).
- Keep PRs small and scoped to one module or fix with its paired tests.
- Report security vulnerabilities privately via GitHub Security Advisories (see [`SECURITY.md`](SECURITY.md))—never open public issues for security bugs.