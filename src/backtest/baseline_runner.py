from collections.abc import Mapping, Sequence
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from src.adapters.ccxt_futures import InstrumentMetadata
from src.backtest.models import BacktestBar, BacktestConfig, WFOResult
from src.backtest.simulated_exchange import SimulatedPerpExchange
from src.backtest.walk_forward import (
    ExpandingWalkForwardEvaluator,
    StrategyRunOutput,
    WFOConfig,
)
from src.execution.exit_manager import AdaptiveExitManager, ExitManagerConfig
from src.execution.multi_account_allocator import StrategySleeve
from src.fees.fee_registry import ExecutionRole, VenueFeeProfile
from src.models.schemas import Candle, OrderSide
from src.regime.mtf_regime import MarketRegime, MTFRegimeClassifier, MTFRegimeConfig


class BaselineStrategyParams(BaseModel):
    """Typed parameters for the causal MTFRegime + AdaptiveExitManager baseline strategy."""

    model_config = ConfigDict(frozen=True)

    ker_period: int = Field(default=14, ge=2)
    tsmom_period: int = Field(default=20, ge=2)
    atr_period: int = Field(default=14, ge=2)
    vol_lookback: int = Field(default=30, ge=10)
    structure_half_window: int = Field(default=6, ge=2)
    trend_enter_ker: float = Field(default=0.35, gt=0.0, lt=1.0)
    trend_exit_ker: float = Field(default=0.20, ge=0.0, lt=1.0)
    min_tsmom_pct: float = Field(default=0.01, gt=0.0)
    atr_sl_multiplier: Decimal = Field(default=Decimal("2.0"), gt=Decimal(0))
    atr_tp_multiplier: Decimal = Field(default=Decimal("3.0"), gt=Decimal(0))
    risk_per_trade_pct: Decimal = Field(default=Decimal("0.005"), gt=Decimal(0), le=Decimal("0.05"))
    max_leverage: Decimal = Field(default=Decimal(3), gt=Decimal(0), le=Decimal(10))
    use_adaptive_exit: bool = True
    partial_tp_r: Decimal = Field(default=Decimal("1.5"), gt=Decimal(0))
    chandelier_atr_mult: Decimal = Field(default=Decimal("3.0"), gt=Decimal(0))
    pending_ttl_bars: int = Field(default=2, ge=1)


def _compute_order_qty(
    *,
    equity: Decimal,
    entry_price: Decimal,
    stop_loss_price: Decimal,
    risk_pct: Decimal,
    risk_multiplier: Decimal,
    max_leverage: Decimal,
    metadata: InstrumentMetadata,
) -> Decimal:
    sl_distance_pct = abs(entry_price - stop_loss_price) / entry_price
    if sl_distance_pct <= Decimal(0):
        return Decimal(0)
    risk_notional = (equity * risk_pct * risk_multiplier) / sl_distance_pct
    lev_cap = equity * max_leverage
    notional = min(risk_notional, lev_cap)
    qty = metadata.round_quantity_floor(notional / entry_price)
    if metadata.min_amount is not None and qty < metadata.min_amount:
        return Decimal(0)
    min_notional = metadata.min_notional_usdt or Decimal(0)
    if qty * entry_price < min_notional:
        return Decimal(0)
    return qty


def run_baseline_backtest(
    bars: Sequence[BacktestBar],
    params: Mapping[str, object],
    backtest_config: BacktestConfig,
    metadata: InstrumentMetadata,
) -> StrategyRunOutput:
    """Execute causal MTFRegime + AdaptiveExitManager over a BacktestBar slice."""
    cfg = BaselineStrategyParams.model_validate(dict(params))
    regime_cfg = MTFRegimeConfig(
        ker_period=cfg.ker_period,
        tsmom_period=cfg.tsmom_period,
        atr_period=cfg.atr_period,
        vol_lookback=cfg.vol_lookback,
        structure_half_window=cfg.structure_half_window,
        trend_enter_ker=cfg.trend_enter_ker,
        trend_exit_ker=cfg.trend_exit_ker,
        min_tsmom_pct=cfg.min_tsmom_pct,
    )
    classifier = MTFRegimeClassifier(regime_cfg)
    exit_mgr = (
        AdaptiveExitManager(
            ExitManagerConfig(
                partial_tp_r=cfg.partial_tp_r,
                chandelier_atr_mult=cfg.chandelier_atr_mult,
            )
        )
        if cfg.use_adaptive_exit
        else None
    )
    run_bt_cfg = backtest_config.model_copy(update={"record_bar_equity": True})
    exchange = SimulatedPerpExchange(run_bt_cfg)

    max_window = max(
        cfg.ker_period + 2,
        cfg.tsmom_period + 2,
        cfg.atr_period + cfg.vol_lookback + 2,
        cfg.structure_half_window * 2 + 2,
    )
    candle_history: list[Candle] = []
    funding_history: list[float] = []
    bar_returns: list[float] = []
    prev_equity = float(run_bt_cfg.initial_equity_usdt)

    for bar in bars:
        candle_history.append(bar.candle)
        if len(candle_history) > max_window:
            del candle_history[0]

        funding_history.append(float(bar.funding_rate))
        if len(funding_history) > 100:
            del funding_history[0]

        snap = classifier.evaluate(candle_history, funding_history=funding_history)
        ker_d = None if snap.ker is None else Decimal(str(round(snap.ker, 6)))
        roc_d = None if snap.roc_return is None else Decimal(str(round(snap.roc_return, 6)))

        exchange.process_bar(
            bar,
            metadata,
            exit_manager=exit_mgr,
            atr=snap.effective_atr,
            ker=ker_d,
            roc=roc_d,
            force_tight_trailing=snap.recommend_tighter_exits,
        )

        # Open new position only when flat, outside warmup, and permitted by regime
        if (
            exchange.position is None
            and exchange.pending_order is None
            and snap.allow_new_entries
            and snap.effective_atr is not None
            and snap.effective_atr > Decimal(0)
            and snap.regime in (MarketRegime.TREND_UP, MarketRegime.TREND_DOWN)
        ):
            side: OrderSide | None = None
            if snap.allow_swing_long:
                side = OrderSide.LONG
            elif snap.allow_swing_short:
                side = OrderSide.SHORT

            if side is not None:
                ref_price = bar.mark_price
                sl_dist = snap.effective_atr * cfg.atr_sl_multiplier
                tp_dist = snap.effective_atr * cfg.atr_tp_multiplier
                sl_price = ref_price - sl_dist if side == OrderSide.LONG else ref_price + sl_dist
                tp_price = ref_price + tp_dist if side == OrderSide.LONG else ref_price - tp_dist

                if sl_price > Decimal(0) and tp_price > Decimal(0):
                    qty = _compute_order_qty(
                        equity=exchange.cash_equity,
                        entry_price=ref_price,
                        stop_loss_price=sl_price,
                        risk_pct=cfg.risk_per_trade_pct,
                        risk_multiplier=snap.risk_multiplier,
                        max_leverage=cfg.max_leverage,
                        metadata=metadata,
                    )
                    if qty > Decimal(0):
                        limit_price = (
                            ref_price
                            if run_bt_cfg.entry_role == ExecutionRole.MAKER
                            else None
                        )
                        exchange.submit_entry_order(
                            bar=bar,
                            metadata=metadata,
                            side=side,
                            sleeve=StrategySleeve.SWING,
                            quantity=qty,
                            stop_loss_price=sl_price,
                            take_profit_price=tp_price,
                            limit_price=limit_price,
                            ttl_bars=cfg.pending_ttl_bars,
                        )

        curr_equity = float(exchange.equity_curve[-1].equity_usdt)
        bar_returns.append((curr_equity - prev_equity) / prev_equity if prev_equity > 0.0 else 0.0)
        prev_equity = curr_equity

    if bars:
        exchange.force_close_all(bars[-1])

    return StrategyRunOutput(
        trades=exchange.trades,
        bars_processed=exchange.bars_processed,
        bars_in_position=exchange.bars_in_position,
        bar_returns=tuple(bar_returns),
    )


def run_default_baseline_wfo(
    bars: Sequence[BacktestBar],
    *,
    metadata: InstrumentMetadata,
    fee_profile: VenueFeeProfile,
    wfo_config: WFOConfig | None = None,
    bt_config: BacktestConfig | None = None,
    parameter_grid: Sequence[Mapping[str, object]] | None = None,
    periods_per_year: float = 8_760.0,
) -> WFOResult:
    """One-call E2E baseline Expanding Walk-Forward evaluation on BacktestBars."""
    effective_bt = bt_config or BacktestConfig(
        initial_equity_usdt=Decimal(10_000),
        fee_profile=fee_profile,
        entry_role=ExecutionRole.MAKER,
        exit_role=ExecutionRole.MAKER,
        touch_through_ticks=1,
    )
    effective_grid: Sequence[Mapping[str, object]] = parameter_grid or (
        {"atr_sl_multiplier": "2.0", "trend_enter_ker": 0.35},
        {"atr_sl_multiplier": "2.5", "trend_enter_ker": 0.30},
    )
    evaluator = ExpandingWalkForwardEvaluator(wfo_config)
    return evaluator.run(
        bars,
        metadata=metadata,
        backtest_config=effective_bt,
        parameter_grid=effective_grid,
        strategy_runner=run_baseline_backtest,
        periods_per_year=periods_per_year,
    )