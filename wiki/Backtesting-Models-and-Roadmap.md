# Backtesting Models and Roadmap

This page documents the quantitative backtesting and Walk-Forward Optimization (WFO) data contracts in `src/backtest/models.py`, and clarifies what is finished versus still planned across the roadmap.

---

## 1. Backtesting & WFO Data Contracts (`src/backtest/models.py`)

> [!IMPORTANT]
> `src/backtest/models.py` currently provides **data models only**. The historical simulation runner, Walk-Forward optimizer loop, and Deflated Sharpe Ratio calculator are planned for Phase 4 and are **not yet implemented**.

### Key Models

| Model | Purpose | Key Validation Rules |
| :--- | :--- | :--- |
| `FootprintBarStats` | Orderflow / footprint bar summary (`delta_norm`, `cvd_divergence`, `relative_poc`, `vah_price`, `val_price`, stacked imbalance counts, `absorption_detected`) | `delta_norm ∈ [-1, 1]`, `relative_poc ∈ [0, 1]`, prices `> 0` |
| `BacktestBar` | Enriched candle bar (`candle`, `mark_price`, optional `index_price`, `funding_rate`, `funding_interval_hours=8`, `open_interest_usdt`, `orderbook`, `footprint`, `macro_event_active`) | `orderbook.symbol == candle.symbol`; `24 % funding_interval_hours == 0` |
| `BacktestConfig` | Simulation rules (`initial_equity_usdt=10000`, `fee_profile`, `entry_role=MAKER`, `exit_role=MAKER`, `touch_through_ticks=1`, `simulated_slippage_bps=2`, `maintenance_margin_pct=0.005`, `record_bar_equity=False`) | Non-negative slippage & ticks; positive equity & maintenance margin |
| `SimulatedPosition` | Open position state (`initial_stop_loss`, `current_stop_loss`, `best_favorable_price`, `worst_adverse_price`, `cumulative_funding_usdt`, `cumulative_fees_usdt`, `bars_held`, `partial_tp_taken`) | Quantities & prices `> 0` |
| `SimulatedTradeRecord` | Closed trade record with `SimulatedExecutionOutcome`, gross/net PnL, total fees, total funding, `realized_r`, `max_favorable_r`, `max_adverse_r` | `total_fee_usdt >= 0`, `bars_held >= 0` |
| `BacktestMetrics` | Summary metrics: net profit/return, win rate, profit factor, annualized Sharpe, Sortino, Calmar, max drawdown (pct & USDT), fees, funding, average R, exposure % | `exposure_pct ∈ [0, 100]` |
| `CostStressTierResult` | Stress-test result under higher fee/slippage tiers (`round_trip_fee_bps`, `slippage_bps`, `profitable`) | — |
| `WFOSlice` | Train → purge gap → out-of-sample test window | All 4 timestamps UTC; enforces `train_start < train_end <= purge_gap_end < test_end` |
| `WFOSliceResult` | Metrics for train and test windows, `best_parameters`, and `walk_forward_efficiency` | — |
| `WFOResult` | Aggregated out-of-sample metrics, `mean_wfe`, `deflated_sharpe_ratio`, `cost_stress_ladder`, `is_overfit`, `verdict_notes` | — |

### Simulated Exit Outcomes (`SimulatedExecutionOutcome`)

`CLOSED_TP_FULL`, `CLOSED_TP_PARTIAL`, `CLOSED_SL`, `CLOSED_MOMENTUM_DECAY`, `CLOSED_TIME_STOP`, `CLOSED_FUNDING_BLEED`, `FORCE_CLOSED_END_OF_DATA`, `LIQUIDATED`.

Notice how every `WFOSlice` enforces a **purge gap** (`train_end <= purge_gap_end < test_end`) to prevent data leakage between training and out-of-sample evaluation.

---

## 2. Project Roadmap & Actual Implementation Status

| Phase | Component | Status in `v0.3.0` |
| :--- | :--- | :--- |
| **Phase 1 — Core Engine & Paper Trading** | Pydantic schemas, TA-Lib indicators, L2 orderbook imbalance, weighted scoring engine, ATR liquidity-aware position sizer, paper executor, pipeline orchestrator | Complete |
| **Phase 1+ — Regime, Fees & Exits** | `MTFRegimeClassifier`, `VenueFeeRegistry` & cost gate, `AdaptiveExitManager` | Complete |
| **Phase 2 — Live CEX Connectivity & Execution** | `CCXTFuturesAdapter` (REST), `MultiAccountLiquidityAllocator`, `wave_scheduler`, `LiveOrderExecutor`, `CircuitBreaker`, `reconcile_account_state` | Complete (REST) |
| **Phase 2 — Live WebSocket Streamer** | Real-time OHLCV/orderbook WebSocket streaming | Not yet built |
| **Phase 3 — Security Vault & Control Plane** | `CredentialVault` (Envelope Encryption), API key policy validator, `SecretScrubbingFilter`, FastAPI control plane (RBAC/rate limit/kill switch), structured JSON logs, Prometheus metrics, TimescaleDB `schema.sql` | Complete (in-memory backends) |
| **Phase 3 — Production Integrations** | External KMS / HashiCorp Vault provider, PostgreSQL/TimescaleDB repository driver, UI dashboard | Not yet built |
| **Phase 4 — Backtest & WFO Evaluator** | Pydantic data contracts (`src/backtest/models.py`) | Models only |
| **Phase 4 — Backtest & WFO Runner** | Event-driven replay engine, WFO optimizer, Deflated Sharpe Ratio, cost-stress runner | Not yet built |
