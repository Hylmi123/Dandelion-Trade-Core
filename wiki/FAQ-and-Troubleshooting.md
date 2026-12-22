# FAQ and Troubleshooting

Quick answers to the most common surprises when installing, configuring, or running `dandelion-trade-core`, followed by a beginner-friendly glossary.

---

## Common Issues & Surprises

### 1. Why is `result.decision.action` always `HOLD`?
Inspect `result.decision.breakdown` and `result.decision.rejection_reason`. The most frequent causes are:
* **Fewer than 200 candles:** `ema_200` is `None`, so the default 30-point `tp_long_macro_ema200` rule scores `0` (max possible score is `70 < 75`).
* **Missing or thin orderbook:** If `orderbook=None` or either side has `0` liquidity inside `±0.5%`, `orderbook_imbalance` is `None` (default 25-point rule scores `0`).
* **RSI outside pullback range:** The default profile only awards its 25 RSI points when `40.0 <= rsi_14 <= 48.0`.
* **Score below `activation_threshold`:** Lowering the threshold or adjusting weights is up to you in your `StrategyProfile`.

### 2. Why is `ema_200`, `adx_14`, or `atr_14` equal to `None`?
Each indicator has a hard minimum candle guard to avoid noisy warm-up values:
* `ema_50`: `50` bars | `ema_200`: `200` bars | `rsi_14`: `15` bars | `atr_14`: `15` bars | `adx_14`: `28` bars.
* `atr_14` also returns `None` if the calculated ATR is `<= 0.0` (completely flat candles).

### 3. Why was my order capped, shrunk, or rejected?
* **`capped_by_liquidity=True`:** The requested notional exceeded **5%** of available in-band (`±0.5%`) L2 orderbook liquidity.
* **Rejected with `approved=False`:** After capping and flooring to `quantity_step`, the quantity dropped to `<= 0` or notional fell below `min_notional_usdt` (`10.0` default).
* **Multi-account wave aborted (`ABORTED_SPREAD_SPIKE` / `ABORTED_LIQUIDITY_FADE`):** During pre-batch requote, spread exceeded `max_requote_spread_pct` (`0.005`) or remaining liquidity cap hit `0`.
* **Multi-account `SCALP` account skipped:** The venue is inside its post-funding caution window and `skip_scalp_in_post_funding_caution=True`.
* **Cost gate rejected:** Expected move was less than `4×` total effective round-trip cost (fees + spread + slippage + funding drag).

### 4. Why did `VenueFeeRegistry` raise `VenueIsolationError` for `hyperliquid`?
By design, `hyperliquid` is marked `is_cex=False` and `execution_enabled=False`. It is registered only so you can compare fee structures—pass `require_execution_enabled=False` when calling `get_profile("hyperliquid", require_execution_enabled=False)` for comparison only.

### 5. Why did `store_credential()` fail?
* **`ForbiddenPermissionError`:** The API key snapshot has `can_withdraw=True` or `can_internal_transfer=True`. Disable both on the exchange.
* **`InsufficientPermissionError`:** `can_read` or `can_trade_futures` is `False`.
* **`IPWhitelistError`:** `ip_restricted=False`, `whitelisted_ips` is empty, contains `0.0.0.0/0` / `::/0`, or does not cover `required_egress_ips`.
* **`PolicyStaleError`:** `verified_at` is older than `max_verification_age_seconds` (default `3600s`). Re-verify permissions and supply a fresh UTC timestamp.

### 6. Why did I get a `ValueError` about timestamps?
Every schema requires **timezone-aware UTC** datetimes. Replace `datetime.now()` with `datetime.now(UTC)` (or `datetime(..., tzinfo=UTC)`). Also ensure candle sequences have **strictly increasing** timestamps with no duplicates.

### 7. Why does `pytest` fail with `ModuleNotFoundError: No module named 'src'` or `'fastapi'`?
You ran a global `pytest` outside the project's virtual environment. Run:
```bash
uv run pytest -v
```
or activate your `.venv` (`source .venv/bin/activate`) before running `pytest`.

### 8. Why does the FastAPI app version say `0.3.1` while `pyproject.toml` says `0.3.0`?
`src/api/control_plane.py` currently hardcodes `version="0.3.1"` in its `FastAPI(...)` constructor, while `pyproject.toml` defines `version = "0.3.0"`. Both refer to the same codebase state.

### 9. How do I publish this `wiki/` folder to the GitHub **Wiki** tab?
GitHub initializes a repository's `.wiki.git` repo only after the **first page is created in the web UI**:
1. Open the repository on GitHub → **Wiki** tab → click **Create the first page** → save any placeholder `Home` page.
2. Clone the wiki repo, copy `wiki/*.md`, update relative links if desired (GitHub Wiki resolves bare names like `Getting-Started` cleanly without `.md`), commit, and push:
   ```bash
   git clone https://github.com/Hylmi123/Dandelion-Trade-Core.wiki.git
   cp Dandelion-Trade-Core/wiki/*.md Dandelion-Trade-Core.wiki/
   # Optional: remove .md extensions in internal links for native GitHub Wiki URLs
   cd Dandelion-Trade-Core.wiki
   git add . && git commit -m "Publish user wiki" && git push
   ```

---

## Glossary

| Term | Plain-English Meaning |
| :--- | :--- |
| **ATR (Average True Range)** | Measures recent price volatility in quote currency; used to set stop-loss distances and trailing stops. |
| **Basis Points (`bps`)** | One hundredth of a percent (`1 bps = 0.01% = 0.0001`). `2 bps` = `0.02%`. |
| **Circuit Breaker** | Automatic safety switch that blocks new trade entries after repeated errors or excessive daily drawdown. |
| **Cost Gate** | Check requiring expected move to be at least `4×` total fees, spread, slippage, and funding drag before entering. |
| **Envelope Encryption** | Two-layer encryption: each secret is encrypted with its own random Data Encryption Key (DEK), and the DEK is encrypted by a Master Key (KEK). |
| **Funding Rate** | Periodic payment between long and short perpetual-futures holders (typically every 8 hours on CEXs). |
| **Hysteresis** | Using a higher threshold to enter a regime (`KER >= 0.35`) than to exit it (`KER < 0.20`), preventing rapid flapping. |
| **KER (Kaufman Efficiency Ratio)** | Measures trend cleanliness from `0` (sideways noise) to `1` (pure directional move). |
| **Linear Perpetual Swap** | Futures contract with no expiry, margined and settled in a stablecoin such as USDT (e.g., `BTC/USDT:USDT`). |
| **Maker / Taker** | Maker orders add liquidity to the orderbook (usually lower fees); taker orders remove liquidity immediately. |
| **Orderbook Imbalance** | Ratio of bid notional to ask notional within `±0.5%` of mid-price (`> 1.0` = more bid support). |
| **Post-Only** | Limit order flag telling the exchange to cancel instead of filling immediately as a taker. |
| **Reduce-Only** | Order flag guaranteeing an SL/TP/emergency order can only shrink/close an existing position, never open a reversed one. |
| **TSMOM** | Time-Series Momentum: percentage price return over a lookback period (`tsmom_period=20`). |
| **Walk-Forward Optimization (WFO)** | Testing strategy parameters on rolling train → purge gap → unseen test windows to detect overfitting. |
