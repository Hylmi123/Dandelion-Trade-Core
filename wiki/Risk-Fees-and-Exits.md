# Risk, Fees, and Exits

Even a strong signal will lose money if positions are oversized, fees eat the expected move, or exits are unmanaged. `dandelion-trade-core` applies three explicit mathematical defenses.

---

## 1. ATR & Liquidity-Aware Position Sizing (`src/risk/position_sizer.py`)

`LiquidityAwarePositionSizer` computes single-account size from **stop-loss distance**, then enforces leverage, liquidity, exchange step rounding, and minimum notional checks.

### Sizing Math

1. **Volatility-scaled Stop Loss & Take Profit**
   * `LONG`: `SL = entry - (ATR × atr_sl_multiplier)`, `TP = entry + (ATR × atr_tp_multiplier)`
   * `SHORT`: `SL = entry + (ATR × atr_sl_multiplier)`, `TP = entry - (ATR × atr_tp_multiplier)`
2. **Risk-budgeted Notional**
   * `stop_loss_pct = (ATR × atr_sl_multiplier) / entry_price`
   * `requested_notional = (account_equity_usdt × max_risk_per_trade_pct) / stop_loss_pct`
3. **Optional Leverage Cap**
   * If `max_leverage` is set: `requested_notional = min(requested_notional, account_equity_usdt × max_leverage)`
4. **5% Orderbook Liquidity Cap (Hard Rule)**
   * Uses `available_ask_liquidity_usdt` for `LONG` and `available_bid_liquidity_usdt` for `SHORT`.
   * If `use_conservative_exit_liquidity=True`, takes `min(entry_side_liquidity, exit_side_liquidity)`.
   * `liquidity_cap_usdt = relevant_liquidity × max_orderbook_depth_pct` (cannot exceed `0.05`, i.e., **5%**).
   * `capped_notional = min(requested_notional, liquidity_cap_usdt)` (sets `capped_by_liquidity=True` if trimmed).
5. **Quantity Floor Rounding & Min-Notional Gate**
   * Floors quantity to `quantity_step` using `Decimal` `ROUND_DOWN`.
   * Rejects (`approved=False`, never raises) if quantity is `<= 0` or `approved_notional_usdt < min_notional_usdt`.

### `RiskConfig` Defaults & Hard Bounds

| Parameter | Default | Allowed Range |
| :--- | :--- | :--- |
| `account_equity_usdt` | *(required)* | Finite `> 0.0` |
| `max_risk_per_trade_pct` | `0.01` (`1%`) | `(0.0, 0.10]` |
| `atr_sl_multiplier` | `2.0` | Finite `> 0.0` |
| `atr_tp_multiplier` | `3.0` | Finite `> 0.0` |
| `max_orderbook_depth_pct` | `0.05` (`5%`) | `(0.0, 0.05]` |
| `min_notional_usdt` | `10.0` | Finite `> 0.0` |
| `max_leverage` | `None` | If set, finite `> 0.0` |
| `use_conservative_exit_liquidity` | `False` | `bool` |

*(For multi-account sizing, see `MultiAccountLiquidityAllocator` in [Paper and Live Execution](Paper-and-Live-Execution.md).)*

---

## 2. Venue Fee Registry & Cost Gate (`src/fees/fee_registry.py`)

`build_default_fee_registry()` pre-loads 7 perpetual futures fee profiles (using exact `Decimal` rates):

| Exchange ID | Maker Fee | Taker Fee | Funding Interval | Token Discount (Disabled by Default) | Execution Enabled? |
| :--- | ---: | ---: | :--- | :--- | :--- |
| `binanceusdm` | `0.020%` (`0.00020`) | `0.050%` (`0.00050`) | `8h` | `BNB` `10%` (`api_eligible=True`) | Yes (CEX) |
| `okx` | `0.020%` (`0.00020`) | `0.050%` (`0.00050`) | `8h` | — | Yes (CEX) |
| `gate` | `0.020%` (`0.00020`) | `0.050%` (`0.00050`) | `8h` | — | Yes (CEX) |
| `bybit` | `0.020%` (`0.00020`) | `0.055%` (`0.00055`) | `8h` | `MNT` `10%` (`api_eligible=False`) | Yes (CEX) |
| `bitget` | `0.020%` (`0.00020`) | `0.060%` (`0.00060`) | `8h` | — | Yes (CEX) |
| `kucoinfutures` | `0.020%` (`0.00020`) | `0.060%` (`0.00060`) | `8h` | — | Yes (CEX) |
| `hyperliquid` | `0.015%` (`0.00015`) | `0.045%` (`0.00045`) | `1h` | — | **No** (`is_cex=False`) |

Requesting `hyperliquid` with `require_execution_enabled=True` raises `VenueIsolationError`. You can still compare fees across venues with `registry.compare_execution_venues(...)`, override per-symbol rates via `set_symbol_override(...)`, or sync live CCXT fee schedules via `sync_live_trading_fees(...)`.

### Post-Funding Caution Window

Each `VenueFeeProfile` tracks UTC funding timestamps (default every `8h`, with `post_funding_caution_minutes=120`, or `10` minutes for `1h` intervals like `hyperliquid`). Calling `profile.is_in_post_funding_caution_window(now_utc)` helps avoid choppy post-funding spreads—`MultiAccountLiquidityAllocator` skips `SCALP` accounts during this window by default.

### How the Cost Gate Works (`evaluate_cost_gate`)

Before entering a trade, the cost gate compares expected profit move against total friction:

* `conservative_funding_drag_pct = max(0, signed_funding_cost_pct)` *(funding rebates are never counted as a subsidy to shrink the denominator)*
* `total_effective_cost_pct = round_trip_fee_pct + spread_pct + estimated_slippage_pct + conservative_funding_drag_pct`
* `move_to_cost_ratio = expected_move_pct / total_effective_cost_pct`

The trade is **rejected** if:
* `move_to_cost_ratio < min_move_to_cost_ratio` (default **`4.0`** — expected move must be at least 4× total round-trip cost), **or**
* `net_expected_move_pct <= 0`.

---

## 3. Adaptive Exit Manager (`src/execution/exit_manager.py`)

For open live positions, `AdaptiveExitManager.evaluate_exit(position, market, metadata)` updates favorable extremes, cumulative funding paid, and bars held, then evaluates exit rules in **strict priority order**:

```mermaid
flowchart TD
    P1["1. Hard Mark-Price Stop Loss hit?"] -- Yes --> E1["FULL_CLOSE_SL"]
    P1 -- No --> P2["2. Funding bleed >= 0.35R and profit < 0.5R?"]
    P2 -- Yes --> E2["FULL_CLOSE_FUNDING_BLEED"]
    P2 -- No --> P3["3. Bars held >= 24 and progress < 0.5R?"]
    P3 -- Yes --> E3["FULL_CLOSE_TIME_STOP"]
    P3 -- No --> P4["4. Not taken yet and unrealized >= 1.5R?"]
    P4 -- Yes --> E4["PARTIAL_CLOSE (40%) + lock breakeven"]
    P4 -- No --> P5["5. Profit >= 0.8R, ROC reversed, and KER < 0.20 or exhaustion?"]
    P5 -- Yes --> E5["FULL_CLOSE_MOMENTUM_DECAY"]
    P5 -- No --> P6["6. Profit >= 1.0R: monotonic ATR trailing stop?"]
    P6 -- Yes --> E6["UPDATE_STOP (Chandelier 3.0 ATR or Climax 1.5 ATR)"]
    P6 -- No --> E7["HOLD"]
```

### `ExitManagerConfig` Defaults

| Parameter | Default | Purpose |
| :--- | :--- | :--- |
| `partial_tp_r` / `partial_tp_fraction` | `1.5` / `0.4` | Take 40% off at `+1.5R` (guards against dust below exchange `min_amount`) |
| `lock_breakeven_on_partial` | `True` | Moves stop loss to breakeven plus fee buffer after partial TP |
| `enable_trailing_after_r` | `1.0` | Activates monotonic ATR trailing stop after `+1.0R` |
| `chandelier_atr_mult` | `3.0` | Normal trailing distance from `best_favorable_price` |
| `climax_extension_r` / `climax_atr_mult` | `4.0` / `1.5` | Tightens trail to `1.5× ATR` on extended moves or `force_tight_trailing=True` |
| `momentum_decay_ker_threshold` / `min_profit_r_for_momentum_exit` | `0.20` / `0.8` | Closes early if momentum reverses and trend efficiency collapses (or `footprint_exhaustion=True`) |
| `max_bars_without_progress` / `min_progress_r_for_time_stop` | `24` / `0.5` | Cuts stagnant positions after 24 bars below `+0.5R` |
| `max_funding_bleed_r` / `funding_bleed_min_profit_r` | `0.35` / `0.5` | Exits if cumulative funding paid eats `>= 0.35R` while profit stays `< 0.5R` |

*(Trailing stops are strictly **monotonic**—they only ever move in your favor, never widen your loss.)*
