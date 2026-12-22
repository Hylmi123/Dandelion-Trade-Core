# Strategy and Scoring

This page explains how `dandelion-trade-core` turns raw candles and orderbook snapshots into deterministic `BUY`, `SELL`, or `HOLD` decisions—and how the multi-timeframe regime classifier adjusts risk dynamically.

---

## 1. Indicators and Warm-Up Guards (`src/indicators/talib_wrapper.py`)

`compute_indicator_payload()` requires:
* A non-empty sequence of `Candle` objects for **one** symbol.
* **Strictly increasing** UTC timestamps (`candle[i].timestamp > candle[i-1].timestamp`).
* Positive, finite OHLC prices.
* If an `OrderbookSnapshot` is passed, its `symbol` must match the candles.

Because indicators can mislead when history is too short, the pipeline returns `None` instead of guessing:

| Indicator Field | Default Period | Minimum Candles Required | Bounds / Guard |
| :--- | :--- | :--- | :--- |
| `ema_50` | `50` | `50` (`ema_fast`) | `None` if fewer or non-finite |
| `ema_200` | `200` | `200` (`ema_slow`) | `None` if fewer or non-finite |
| `rsi_14` | `14` | `15` (`rsi_period + 1`) | Clamped to `[0.0, 100.0]` |
| `adx_14` | `14` | `28` (`adx_period * 2`) | Clamped to `[0.0, 100.0]` |
| `atr_14` | `14` | `15` (`atr_period + 1`) | Must be strictly `> 0.0`, else `None` |
| `orderbook_imbalance` | `±0.5%` band | Requires `orderbook` | `bid_liquidity / ask_liquidity` using exact `Decimal` math; `None` if either side has `0` liquidity or `orderbook` is omitted |

### How Orderbook Imbalance Is Calculated

`calculate_orderbook_imbalance(orderbook, spread_band_pct=0.005)`:
1. Finds `best_bid` and `best_ask`, verifies both are positive and uncrossed (`best_ask >= best_bid`), and computes `mid_price = (best_bid + best_ask) / 2`.
2. Keeps only bids at or above `mid_price * (1 - 0.005)` and asks at or below `mid_price * (1 + 0.005)`.
3. Sums notional (`price × quantity`) on each side as `available_bid_liquidity_usdt` and `available_ask_liquidity_usdt`.
4. Computes `orderbook_imbalance = bid_liquidity / ask_liquidity`. Values `> 1.0` indicate heavier bid support than ask supply inside the band.

---

## 2. Weighted Confluence Scoring (`src/engine/scoring_engine.py`)

Rather than brittle all-or-nothing chains, `WeightedScoringEngine` scores a strategy from **0 to 100 points**:

* Every `ScoringRule` awards its `weight` when it passes, or `0.0` when it fails **or when its metric is `None`** (missing data never throws an exception or silently passes).
* Total rule weights inside a `StrategyProfile` cannot exceed `100.0` (floating-point tolerance `1e-6`).
* If `total_score >= activation_threshold` (default `75.0`), the engine emits `BUY` (for `LONG` profiles) or `SELL` (for `SHORT` profiles).
* Otherwise it emits `HOLD` with a `rejection_reason` stating the exact score, threshold, and deficit.
* Every `SignalDecision` includes a complete `breakdown` tuple with each rule's `passed` flag, `observed_value`, `points_awarded`, `max_points`, and `reason`.

### Supported Metrics & Operators

| Metric | Formula / Source |
| :--- | :--- |
| `price_vs_ema200_pct` | `((close_price - ema_200) / ema_200) * 100.0` |
| `price_vs_ema50_pct` | `((close_price - ema_50) / ema_50) * 100.0` |
| `rsi_14` | Latest `RSI(14)` (`0–100`) |
| `adx_14` | Latest `ADX(14)` (`0–100`) |
| `orderbook_imbalance` | Bid/Ask notional liquidity ratio within `±0.5%` |

Supported `RuleOperator` values: `gt` (`>`), `gte` (`>=`), `lt` (`<`), `lte` (`<=`), and `between` (inclusive `threshold_min <= value <= threshold_max`).

### Built-In Default Profile (`build_default_trend_pullback_profile()`)

* **Profile ID:** `default_trend_pullback_long_v2`
* **Regime / Direction:** `TREND_PULLBACK` / `LONG`
* **Activation Threshold:** `75.0` / `100.0`

| Rule ID | Metric | Condition | Weight |
| :--- | :--- | :--- | ---: |
| `tp_long_macro_ema200` | `price_vs_ema200_pct` | `> 0.0` (price above EMA 200) | `30.0` |
| `tp_long_adx_strength` | `adx_14` | `>= 25.0` (active trend) | `20.0` |
| `tp_long_rsi_pullback` | `rsi_14` | `BETWEEN 40.0 and 48.0` (pullback zone) | `25.0` |
| `tp_long_orderbook_imbalance` | `orderbook_imbalance` | `>= 1.3` (bid-heavy book) | `25.0` |

*Notice:* Even if you have fewer than 200 candles (so `ema_200` is `None` and the 30-point rule scores `0`), the maximum remaining score is `70.0 < 75.0`, automatically keeping the engine in `HOLD`.

### Contradictory Rule Guardrails

`StrategyProfile` enforces regime consistency at construction time:
* Every rule's `regime` and `direction` must match the profile's `regime` and `direction`.
* On `rsi_14`, the validator rejects contradictory triggers:
  * `MOMENTUM_BREAKOUT` + `LONG`: rejects `lt`/`lte` with `threshold_min <= 35.0`.
  * `MOMENTUM_BREAKOUT` + `SHORT`: rejects `gt`/`gte` with `threshold_min >= 65.0`.
  * `MEAN_REVERSION` + `LONG`: rejects `gt`/`gte` with `threshold_min > 65.0`.
  * `MEAN_REVERSION` + `SHORT`: rejects `lt`/`lte` with `threshold_min < 35.0`.

### Custom Strategy Profile Example

```python
from src.engine import StrategyProfile, WeightedScoringEngine
from src.models.schemas import RuleOperator, ScoringRule, StrategyRegime

profile = StrategyProfile(
    profile_id="my_breakout_short_v1",
    name="Breakout Short",
    regime=StrategyRegime.MOMENTUM_BREAKOUT,
    direction="SHORT",
    activation_threshold=70.0,
    rules=(
        ScoringRule(
            rule_id="macro_below_ema200",
            description="Close below EMA 200",
            regime=StrategyRegime.MOMENTUM_BREAKOUT,
            direction="SHORT",
            metric="price_vs_ema200_pct",
            operator=RuleOperator.LT,
            threshold_min=0.0,
            weight=40.0,
        ),
        ScoringRule(
            rule_id="strong_adx",
            description="ADX confirms momentum",
            regime=StrategyRegime.MOMENTUM_BREAKOUT,
            direction="SHORT",
            metric="adx_14",
            operator=RuleOperator.GTE,
            threshold_min=25.0,
            weight=30.0,
        ),
        ScoringRule(
            rule_id="ask_pressure",
            description="Asks outweigh bids inside spread band",
            regime=StrategyRegime.MOMENTUM_BREAKOUT,
            direction="SHORT",
            metric="orderbook_imbalance",
            operator=RuleOperator.LTE,
            threshold_min=0.8,
            weight=30.0,
        ),
    ),
)

engine = WeightedScoringEngine(profile)
```

---

## 3. Multi-Timeframe Regime Classifier (`src/regime/mtf_regime.py`)

`MTFRegimeClassifier` is a causal (no look-ahead) classifier that decides **whether trading is safe** and **how much to scale risk**, based on:

* **Kaufman Efficiency Ratio (KER)** — trend cleanliness (`0` = choppy, `1` = straight line). Uses hysteresis (`trend_enter_ker=0.35`, `trend_exit_ker=0.20`) so it does not flip rapidly at the boundary.
* **TSMOM & ROC** — directional momentum (`min_tsmom_pct=0.01`, i.e., `1%`).
* **Wilder ATR Percentile** — current volatility rank against `vol_lookback=60` bars (`squeeze_vol_percentile=0.15`, `stress_vol_percentile=0.95`), with an anti-compression floor `min_atr_pct_floor=0.002` (`0.2%`).
* **Swing Structure** — compares the latest `half_window=10` bars against the prior 10 bars to classify `HH_HL`, `LH_LL`, or `MIXED` on both primary and optional macro candles.
* **Funding Crowding** — z-score (`stress_funding_z=2.5`, minimum `12` samples) and consecutive persistence streak (`persistent_funding_threshold=0.0003`, `persistent_funding_min_bars=6`).

### Regime Priority & Default Behavior

```mermaid
flowchart TD
    A["Evaluate Inputs"] --> W{"KER, TSMOM, or ATR% missing?"}
    W -- Yes --> R1["WARMUP (Immediate Override): risk=0, entries blocked"]
    W -- No --> S{"ATR% >= 0.95 or abs(funding_z) >= 2.5?"}
    S -- Yes --> R2["STRESS_CROWDED (Immediate Override): risk=0, tighter exits"]
    S -- No --> H["Candidate: TREND_UP / TREND_DOWN / VOL_SQUEEZE / RANGE_SIDEWAYS"]
    H --> M{"Confirmed for min_regime_bars (default 2)?"}
    M -- Yes --> SW["Switch Active Regime"]
    M -- No --> KP["Keep Current Regime"]
```

| `MarketRegime` | Default `risk_multiplier` | Swing Allowed? | Scalp Allowed? |
| :--- | :--- | :--- | :--- |
| `WARMUP` | `0` | No | No |
| `STRESS_CROWDED` | `0` (`stress_risk_multiplier`) | No | No (`recommend_tighter_exits=True`) |
| `TREND_UP` (aligned with macro) | `1.0` | Long | Long |
| `TREND_DOWN` (aligned with macro) | `1.0` | Short | Short |
| `TREND_UP`/`DOWN` (counter-trend) | `0.5` | Only if `allow_counter_trend_swing=True` | Trend direction only |
| `VOL_SQUEEZE` | `0.5` | No | Direction not opposed by macro bias |
| `RANGE_SIDEWAYS` | `0.5` | No | Yes if `allow_scalp_in_range=True` |

If funding stays persistently crowded (`>= 6` bars at `|funding| >= 0.0003`), `risk_multiplier` is additionally capped at `0.75` and `recommend_tighter_exits` is set to `True`. If `|funding_z| >= 2.0`, `recommend_tighter_exits` is also set to `True`.

Convert any `MTFRegimeSnapshot` straight into an allocator context with:

```python
risk_ctx = snapshot.to_risk_adjustment_context(
    external_risk_multiplier=Decimal("1"),
    external_block_new_entries=False,
)
```
