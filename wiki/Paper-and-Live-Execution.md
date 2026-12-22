# Paper and Live Execution

Always validate strategies in **paper trading** first, then **exchange sandbox/testnet**, before sending live orders. This page covers every execution component from simulation to multi-account live orchestration.

---

## 1. Deterministic Paper Trading (`src/execution/paper_executor.py`)

`PaperTradingExecutor` simulates fills with conservative assumptions so results are realistic rather than optimistic:

* **Entry:** Applies taker fee (`0.0005` default) and adverse slippage (`2.0 bps` default): `LONG` fills higher, `SHORT` fills lower. Validates that the post-slippage entry still sits strictly between SL and TP.
* **Exit Priority (Worst-Case First):** On each candle in `on_candle(candle)`, **Stop Loss is checked before Take Profit**. If a single candle touches both SL and TP, it records `CLOSED_SL`.
* **Exit Fees & Slippage:** `CLOSED_SL` pays taker fee and uses `stop_loss_slippage_bps` (falls back to `slippage_bps`). `CLOSED_TP` pays maker fee (`0.0002` default) and applies `slippage_bps` only if `apply_slippage_to_maker_tp=True`.
* **No Duplicate Symbols:** Rejects a second open position on the same symbol unless `allow_multiple_open_per_symbol=True`.
* **Performance Summary:** `get_performance_summary()` returns equity, peak balance, `max_drawdown_pct`, wins/losses, `win_rate_pct`, realized PnL, and total fees paid.

---

## 2. CCXT Futures Adapter (`src/adapters/ccxt_futures.py`)

`CCXTFuturesAdapter` wraps any async `ccxt` client (created via `create_ccxt_futures_client(..., sandbox=True)` with `enableRateLimit=True` and `defaultType="swap"`).

### Safety Checks Built In

* **Strict Linear Swap Isolation (`load_instrument_metadata`):**
  * Requires symbol format `BASE/QUOTE:SETTLE` (e.g., `BTC/USDT:USDT`).
  * Rejects inactive markets, spot, options, and inverse contracts (`MarketIsolationError`).
  * Checks settle currency is in `allowed_settle_currencies` (default `("USDT",)`).
  * Supports `TICK_SIZE` and `DECIMAL_PLACES` precision modes (rejects `SIGNIFICANT_DIGITS`).
* **Closed Candles Only (`fetch_candles`):** Deduplicates, sorts ascending, validates OHLC bounds, and excludes the still-forming bar when `exclude_unclosed=True`.
* **Orderbook Freshness & Sanity (`fetch_orderbook_snapshot`):**
  * Rejects missing timestamps (`require_exchange_timestamp=True`), stale snapshots (`max_orderbook_age_ms=5_000`), excessive future clock skew (`max_future_skew_ms=2_000`), crossed/locked books, and excessive spread (`max_spread_pct=0.02`).
  * Aggregates duplicate price levels and converts contract quantities to base units when `orderbook_qty_is_contracts=True`.
* **Automatic Retries:** Retries transient errors (`NetworkError`, `RequestTimeout`, `ExchangeNotAvailable`, `RateLimitExceeded`, `DDoSProtection`, `OnMaintenance`, `TimeoutError`, `ConnectionError`, `OSError`) up to `max_retries=3` with exponential backoff (`200 ms` to `5_000 ms`) and `[0.8, 1.2)` jitter. Fatal errors (`AuthenticationError`, `InsufficientFunds`, `BadSymbol`, etc.) fail immediately.

> [!NOTE]
> `CCXTFuturesAdapter` currently uses **REST polling**. A live WebSocket streamer has not been implemented yet.

---

## 3. Multi-Account Allocator & Wave Scheduler

When trading multiple accounts on the same signal, firing simultaneous market orders causes accounts to **front-run each other**. Two modules prevent that:

### `MultiAccountLiquidityAllocator` (`src/execution/multi_account_allocator.py`)

`plan_wave(...)` evaluates a `SignalDecision` across a list of `AccountAllocationProfile` entries:

1. Rejects `HOLD` signals or blocked `RiskAdjustmentContext` inputs.
2. Runs `evaluate_cost_gate(...)` when `enforce_cost_gate=True`.
3. Per account, filters out: inactive accounts, `SCALP` accounts during post-funding caution windows, accounts at `max_correlated_positions`, and accounts with no remaining portfolio heat (`max_portfolio_heat_pct - current_open_risk_pct <= 0`).
4. Sizes each account from its risk budget (`equity × max_risk_per_trade_pct × risk_multiplier / sl_distance_pct`), capped by `max_leverage`.
5. If combined desired notional exceeds **5%** of available in-band liquidity (`±0.5%`), scales all accounts **pro-rata** weighted by `tier_weight`.
6. Floors quantities to `metadata.quantity_step`, clamps `max_amount`, checks minimums, and hands the approved quantities to the scheduler.

### `wave_scheduler` (`src/execution/wave_scheduler.py`)

* **Batch Splitting:** Breaks each account's order into chunks up to `max_batch_notional_usdt=2500` (max `5` batches per account). Tiny trailing remainders ("dust") below minimum notional merge into the previous batch.
* **Round-Robin Jitter:** Shuffles accounts per round using the provided `random.Random` RNG. Batch `0` dispatches immediately (`delay_ms=0`); every subsequent batch waits a random **`50–300 ms`** delay.
* **Deterministic Idempotency IDs:** `build_deterministic_client_order_id(...)` creates a 28-character SHA-256 ID (`dtc` + 25 hex chars) keyed by `wave_id`, `account_id`, `batch_index`, and order leg (`E` entry, `S` stop-loss, `T` take-profit).
* **Pre-Batch Requote (`execute_wave_batches_with_requote`):** Before each batch after batch `0`, fetches a fresh orderbook via `requote_fn()`. If the spread spikes above `max_requote_spread_pct` (`0.005`) or remaining liquidity cap hits `0`, the **entire remaining wave aborts**. If liquidity shrinks, the batch size is shrunk on the fly (or aborted individually if below exchange minimums).

---

## 4. Live Order Executor (`src/execution/live_executor.py`)

`LiveOrderExecutor.execute_batch(...)` handles one `ScheduledBatchOrder` safely end-to-end:

```mermaid
sequenceDiagram
    participant E as LiveOrderExecutor
    participant B as CircuitBreaker
    participant X as Exchange (CCXT)
    E->>E: Deduplicate client_order_id
    E->>B: is_entry_allowed(account_id)
    alt Blocked
        B-->>E: BLOCKED_CIRCUIT_BREAKER
    else Allowed
        E->>X: Submit Limit Order (postOnly=True for MAKER)
        E->>X: Poll status until filled or limit_order_timeout_ms (3000 ms)
        opt Timeout
            E->>X: Cancel Order
            E->>X: Re-fetch Order (cancel-fill race guard)
        end
        alt filled_qty > 0
            E->>X: Place reduce-only stop_market SL (mark_price, retries)
            alt SL Placed
                E->>X: Place optional reduce-only limit TP
            else SL Failed
                E->>B: trip_account()
                E->>X: Emergency reduce-only market close
            end
        end
    end
```

### Key Safety Defaults (`LiveExecutorConfig`)

| Option | Default | Behavior |
| :--- | :--- | :--- |
| `post_only` | `True` | Rejects instead of paying taker fees on `MAKER` entries (`POST_ONLY_REJECTED`) |
| `limit_order_timeout_ms` | `3_000` | Cancels unfilled orders after 3 seconds and re-fetches to catch race-condition fills |
| `poll_interval_ms` | `250` | Poll cadence (must be `<= limit_order_timeout_ms`) |
| `sl_trigger_price_type` | `"mark_price"` | Uses mark price (`MARK_PRICE`) or last price (`CONTRACT_PRICE`) to reduce wick stop-outs |
| `max_sl_retries` / `sl_retry_backoff_ms` | `2` / `150` | Retries stop-loss placement with exponential backoff (`150 ms × 2**attempt`) |
| `emergency_close_on_sl_failure` | `True` | Closes the position with a reduce-only market order if SL placement fails after retries |
| `max_consecutive_errors` | `3` | Account breaker threshold (global trips at `2×`, i.e., `6`) |
| `max_daily_drawdown_pct` | `0.05` (`5%`) | Trips account breaker when daily equity drawdown reaches `5%` |

Every attempt produces an immutable `ExecutionTelemetry` record capturing requested vs filled qty, fill ratio, realized slippage (bps), fee estimate, latency, SL/TP order IDs, and final `ExecutionOutcome` (`FILLED`, `PARTIALLY_FILLED`, `TIMED_OUT_UNFILLED`, `POST_ONLY_REJECTED`, `BLOCKED_CIRCUIT_BREAKER`, `DUPLICATE_IGNORED`, `FAILED`, `EMERGENCY_CLOSED`, or `UNPROTECTED_CRITICAL`).

---

## 5. Circuit Breaker & Reconciliation

### `CircuitBreaker` (`src/execution/circuit_breaker.py`)
* **Two scopes:** Per-account and global.
* **Auto-trip triggers:**
  * `record_error(account_id, reason)` trips the account after `max_consecutive_errors` (`3`) consecutive errors, and trips **global** at `2×` (`6`).
  * `record_equity(account_id, equity)` resets the UTC day baseline on day rollover and trips the account when drawdown `>= max_daily_drawdown_pct` (`5%`).
* **Recovery:** `record_success()` resets error counters to `0`, but **never** automatically clears a tripped breaker—an operator must explicitly call `reset_account()` or `reset_global()` (or use the Control Plane API with `CONFIRM_RESET`).

### `reconcile_account_state()` (`src/execution/reconciliation.py`)
Run periodically to verify exchange reality matches expectations:
* Fetches open positions and open orders.
* Flags **orphan reduce-only orders** with no matching position (and cancels them when `cancel_orphan_protection_orders=True`).
* Sums stop-protection quantities for every open position. If a position has **no stop order** (`UNPROTECTED_POSITION`) or **insufficient protection qty** (`PROTECTION_QTY_MISMATCH`), it immediately **trips the account circuit breaker**.
