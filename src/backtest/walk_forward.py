from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from src.adapters.ccxt_futures import InstrumentMetadata
from src.backtest.metrics import (
    DEFAULT_COST_STRESS_TIERS,
    CostStressTierSpec,
    compute_backtest_metrics,
    compute_deflated_sharpe_ratio,
    evaluate_cost_stress_ladder,
)
from src.backtest.models import (
    BacktestBar,
    BacktestConfig,
    BacktestMetrics,
    SimulatedTradeRecord,
    WFOResult,
    WFOSlice,
    WFOSliceResult,
)


class StrategyRunOutput(BaseModel):
    """Output returned by a pluggable strategy runner on one IS or OOS bar slice."""

    model_config = ConfigDict(frozen=True)

    trades: tuple[SimulatedTradeRecord, ...]
    bars_processed: int = Field(..., ge=0)
    bars_in_position: int = Field(..., ge=0)
    bar_returns: tuple[float, ...] = ()


StrategyRunnerFn = Callable[
    [Sequence[BacktestBar], Mapping[str, object], BacktestConfig, InstrumentMetadata],
    StrategyRunOutput,
]


class WFOConfig(BaseModel):
    """Configuration controlling expanding folds, embargo gap, holdout, and overfit gates."""

    model_config = ConfigDict(frozen=True)

    initial_train_bars: int = Field(default=120, ge=10)
    purge_gap_bars: int = Field(default=12, ge=0)
    test_bars: int = Field(default=40, ge=5)
    step_bars: int | None = Field(default=None, ge=1)
    sealed_holdout_bars: int = Field(default=0, ge=0)
    min_train_trades: int = Field(default=1, ge=0)
    max_allowed_drawdown_pct: Decimal = Field(default=Decimal(50), gt=Decimal(0), le=Decimal(100))
    min_mean_wfe: Decimal = Field(default=Decimal("0.5"), ge=Decimal(0))
    min_dsr: Decimal = Field(default=Decimal("0.95"), ge=Decimal(0), le=Decimal(1))
    cost_stress_tiers: tuple[CostStressTierSpec, ...] = DEFAULT_COST_STRESS_TIERS


def _validate_bar_timeline(bars: Sequence[BacktestBar]) -> None:
    if not bars:
        raise ValueError("bars sequence must not be empty.")
    symbol = bars[0].symbol
    for idx in range(len(bars)):
        if bars[idx].symbol != symbol:
            raise ValueError(
                f"Symbol mismatch at bar {idx}: '{bars[idx].symbol}' != '{symbol}'."
            )
        if idx > 0 and bars[idx].timestamp <= bars[idx - 1].timestamp:
            raise ValueError(f"BacktestBar timestamps must be strictly increasing at index {idx}.")


def generate_expanding_wfo_slices(
    bars: Sequence[BacktestBar],
    *,
    initial_train_bars: int,
    purge_gap_bars: int,
    test_bars: int,
    step_bars: int | None = None,
    sealed_holdout_bars: int = 0,
) -> tuple[tuple[WFOSlice, int, int, int], ...]:
    """Build expanding WFO slices returning (WFOSlice, train_end_idx, test_start_idx, test_end_idx)."""
    _validate_bar_timeline(bars)
    if initial_train_bars < 2 or test_bars < 2 or purge_gap_bars < 0 or sealed_holdout_bars < 0:
        raise ValueError("Invalid fold bar counts passed to generate_expanding_wfo_slices.")

    usable_len = len(bars) - sealed_holdout_bars
    if usable_len <= initial_train_bars + purge_gap_bars + test_bars - 1:
        raise ValueError(
            f"Not enough usable bars ({usable_len}) for initial_train={initial_train_bars}, "
            f"purge_gap={purge_gap_bars}, test={test_bars}, sealed={sealed_holdout_bars}."
        )

    stride = test_bars if step_bars is None else step_bars
    if stride < 1:
        raise ValueError(f"step_bars must be >= 1, got {stride}.")

    slices: list[tuple[WFOSlice, int, int, int]] = []
    slice_idx = 0
    train_end_idx = initial_train_bars

    while True:
        test_start_idx = train_end_idx + purge_gap_bars
        test_end_idx = test_start_idx + test_bars
        if test_end_idx > usable_len:
            break

        # WFOSlice enforces strict train_end <= purge_gap_end < test_end on timestamps.
        # Map purge_gap_end to the last bar strictly before test_start_idx.
        gap_end_ts = max(
            bars[test_start_idx - 1].timestamp,
            bars[train_end_idx - 1].timestamp,
        )

        wfo_slice = WFOSlice(
            slice_index=slice_idx,
            train_start=bars[0].timestamp,
            train_end=bars[train_end_idx - 1].timestamp,
            purge_gap_end=gap_end_ts,
            test_end=bars[test_end_idx - 1].timestamp,
        )
        slices.append((wfo_slice, train_end_idx, test_start_idx, test_end_idx))
        slice_idx += 1
        train_end_idx += stride

    if not slices:
        raise ValueError("No valid expanding walk-forward slices could be constructed.")
    return tuple(slices)


def _objective_score(
    metrics: BacktestMetrics,
    *,
    min_train_trades: int,
    max_allowed_drawdown_pct: Decimal,
) -> tuple[int, Decimal, Decimal]:
    """Deterministic ranking tuple: (eligibility, primary_sharpe_or_return, net_return_pct)."""
    eligible = int(
        metrics.total_trades >= min_train_trades
        and metrics.max_drawdown_pct <= max_allowed_drawdown_pct
    )
    primary = (
        metrics.annualized_sharpe
        if metrics.annualized_sharpe is not None
        else metrics.net_return_pct
    )
    return (eligible, primary, metrics.net_return_pct)


def _trade_returns_from_trades(
    trades: Sequence[SimulatedTradeRecord],
    initial_equity: Decimal,
) -> list[float]:
    returns: list[float] = []
    equity = float(initial_equity)
    for trade in trades:
        if equity <= 0.0:
            break
        pnl_f = float(trade.net_pnl_usdt)
        returns.append(pnl_f / equity)
        equity += pnl_f
    return returns


class ExpandingWalkForwardEvaluator:
    """Runs expanding walk-forward evaluation with purge gaps, DSR, and cost-stress gating."""

    def __init__(self, config: WFOConfig | None = None) -> None:
        self._config: WFOConfig = config or WFOConfig()

    @property
    def config(self) -> WFOConfig:
        return self._config

    def run(
        self,
        bars: Sequence[BacktestBar],
        *,
        metadata: InstrumentMetadata,
        backtest_config: BacktestConfig,
        parameter_grid: Sequence[Mapping[str, object]],
        strategy_runner: StrategyRunnerFn,
        periods_per_year: float = 365.0,
    ) -> WFOResult:
        if not parameter_grid:
            raise ValueError("parameter_grid must contain at least one parameter candidate.")

        fold_specs = generate_expanding_wfo_slices(
            bars,
            initial_train_bars=self._config.initial_train_bars,
            purge_gap_bars=self._config.purge_gap_bars,
            test_bars=self._config.test_bars,
            step_bars=self._config.step_bars,
            sealed_holdout_bars=self._config.sealed_holdout_bars,
        )

        slice_results: list[WFOSliceResult] = []
        stitched_trades: list[SimulatedTradeRecord] = []
        stitched_bar_returns: list[float] = []
        total_oos_bars = 0
        total_oos_bars_in_pos = 0
        wfe_values: list[Decimal] = []

        for wfo_slice, train_end_idx, test_start_idx, test_end_idx in fold_specs:
            train_slice = bars[:train_end_idx]
            test_slice = bars[test_start_idx:test_end_idx]

            best_params: dict[str, object] | None = None
            best_train_metrics: BacktestMetrics | None = None
            best_score: tuple[int, Decimal, Decimal] | None = None

            for candidate_params in parameter_grid:
                params_copy = dict(candidate_params)
                train_out = strategy_runner(train_slice, params_copy, backtest_config, metadata)
                train_metrics = compute_backtest_metrics(
                    train_out.trades,
                    initial_equity_usdt=backtest_config.initial_equity_usdt,
                    bars_processed=train_out.bars_processed,
                    bars_in_position=train_out.bars_in_position,
                    bar_returns=train_out.bar_returns if train_out.bar_returns else None,
                    periods_per_year=periods_per_year,
                )
                score = _objective_score(
                    train_metrics,
                    min_train_trades=self._config.min_train_trades,
                    max_allowed_drawdown_pct=self._config.max_allowed_drawdown_pct,
                )
                if best_score is None or score > best_score:
                    best_score = score
                    best_params = params_copy
                    best_train_metrics = train_metrics

            assert best_params is not None and best_train_metrics is not None

            test_out = strategy_runner(test_slice, best_params, backtest_config, metadata)
            test_metrics = compute_backtest_metrics(
                test_out.trades,
                initial_equity_usdt=backtest_config.initial_equity_usdt,
                bars_processed=test_out.bars_processed,
                bars_in_position=test_out.bars_in_position,
                bar_returns=test_out.bar_returns if test_out.bar_returns else None,
                periods_per_year=periods_per_year,
            )

            fold_wfe: Decimal | None = None
            if (
                best_train_metrics.annualized_sharpe is not None
                and best_train_metrics.annualized_sharpe > Decimal(0)
                and test_metrics.annualized_sharpe is not None
            ):
                fold_wfe = test_metrics.annualized_sharpe / best_train_metrics.annualized_sharpe
                wfe_values.append(fold_wfe)

            slice_results.append(
                WFOSliceResult(
                    slice_index=wfo_slice.slice_index,
                    train_metrics=best_train_metrics,
                    test_metrics=test_metrics,
                    best_parameters=best_params,
                    walk_forward_efficiency=fold_wfe,
                )
            )
            stitched_trades.extend(test_out.trades)
            if test_out.bar_returns:
                stitched_bar_returns.extend(test_out.bar_returns)
            total_oos_bars += test_out.bars_processed
            total_oos_bars_in_pos += test_out.bars_in_position

        agg_metrics = compute_backtest_metrics(
            stitched_trades,
            initial_equity_usdt=backtest_config.initial_equity_usdt,
            bars_processed=total_oos_bars,
            bars_in_position=total_oos_bars_in_pos,
            bar_returns=stitched_bar_returns if stitched_bar_returns else None,
            periods_per_year=periods_per_year,
        )
        mean_wfe = (
            sum(wfe_values, Decimal(0)) / Decimal(len(wfe_values))
            if wfe_values
            else None
        )

        dsr_returns = (
            stitched_bar_returns
            if len(stitched_bar_returns) >= 4
            else _trade_returns_from_trades(stitched_trades, backtest_config.initial_equity_usdt)
        )
        dsr = compute_deflated_sharpe_ratio(
            dsr_returns,
            num_trials=len(parameter_grid),
        )
        stress_ladder = evaluate_cost_stress_ladder(
            stitched_trades,
            initial_equity_usdt=backtest_config.initial_equity_usdt,
            tiers=self._config.cost_stress_tiers,
            periods_per_year=periods_per_year,
        )

        reasons: list[str] = []
        if agg_metrics.total_trades == 0:
            reasons.append("No OOS trades executed.")
        if agg_metrics.net_profit_usdt <= Decimal(0):
            reasons.append(f"OOS net profit is non-positive ({agg_metrics.net_profit_usdt:.2f}).")
        if mean_wfe is not None and mean_wfe < self._config.min_mean_wfe:
            reasons.append(f"mean WFE ({mean_wfe:.2f}) < minimum ({self._config.min_mean_wfe}).")
        if dsr is not None and dsr < self._config.min_dsr:
            reasons.append(f"DSR ({dsr:.4f}) < minimum ({self._config.min_dsr}).")

        standard_tier = next((t for t in stress_ladder if t.tier_name == "STANDARD"), None)
        if standard_tier is not None and not standard_tier.profitable:
            reasons.append("Strategy failed STANDARD cost-stress tier.")

        is_overfit = len(reasons) > 0
        notes = (
            "PASS: Passed WFE, DSR, and cost-stress gates."
            if not is_overfit
            else f"REJECTED: {'; '.join(reasons)}"
        )

        return WFOResult(
            symbol=metadata.symbol,
            total_slices=len(slice_results),
            slices=tuple(slice_results),
            aggregated_oos_metrics=agg_metrics,
            mean_wfe=mean_wfe,
            deflated_sharpe_ratio=dsr,
            cost_stress_ladder=stress_ladder,
            is_overfit=is_overfit,
            verdict_notes=notes,
        )