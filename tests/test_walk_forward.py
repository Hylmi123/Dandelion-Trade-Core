from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.adapters.ccxt_futures import InstrumentMetadata
from src.backtest.models import (
    BacktestBar,
    BacktestConfig,
    SimulatedExecutionOutcome,
    SimulatedTradeRecord,
)
from src.backtest.walk_forward import (
    ExpandingWalkForwardEvaluator,
    StrategyRunOutput,
    WFOConfig,
    generate_expanding_wfo_slices,
)
from src.execution.multi_account_allocator import StrategySleeve
from src.fees import build_default_fee_registry
from src.models.schemas import Candle, OrderSide

_T0 = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)


def _meta() -> InstrumentMetadata:
    return InstrumentMetadata(
        symbol="BTC/USDT:USDT",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contract_size=Decimal(1),
        quantity_step=Decimal("0.001"),
        price_tick=Decimal("0.1"),
        min_amount=Decimal("0.001"),
        min_notional_usdt=Decimal(5),
    )


def _bars(count: int) -> list[BacktestBar]:
    items: list[BacktestBar] = []
    for i in range(count):
        ts = _T0 + timedelta(hours=i)
        p = 50000.0 + float(i * 10)
        items.append(
            BacktestBar(
                candle=Candle(
                    symbol="BTC/USDT:USDT",
                    timeframe="1h",
                    timestamp=ts,
                    open=p,
                    high=p + 50.0,
                    low=p - 50.0,
                    close=p + 5.0,
                    volume=100.0,
                ),
                mark_price=Decimal(str(p)),
                funding_rate=Decimal("0.0001"),
            )
        )
    return items


def _make_trade(ts: datetime, gross_pnl: Decimal, fee: Decimal = Decimal(5)) -> SimulatedTradeRecord:
    return SimulatedTradeRecord(
        symbol="BTC/USDT:USDT",
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SWING,
        entry_timestamp=ts,
        exit_timestamp=ts + timedelta(hours=1),
        entry_price=Decimal(50000),
        exit_price=Decimal(50500),
        quantity=Decimal("0.2"),
        outcome=(
            SimulatedExecutionOutcome.CLOSED_TP_FULL
            if gross_pnl > fee
            else SimulatedExecutionOutcome.CLOSED_SL
        ),
        gross_pnl_usdt=gross_pnl,
        total_fee_usdt=fee,
        total_funding_usdt=Decimal(0),
        net_pnl_usdt=gross_pnl - fee,
        realized_r=Decimal(1) if gross_pnl > fee else Decimal(-1),
        bars_held=1,
    )


def test_generate_expanding_slices_respects_purge_gap_and_sealed_holdout() -> None:
    bars = _bars(100)
    slices = generate_expanding_wfo_slices(
        bars,
        initial_train_bars=40,
        purge_gap_bars=5,
        test_bars=15,
        sealed_holdout_bars=20,
    )
    # Usable length = 80:
    # Fold 0: train [0, 40), gap [40, 45), test [45, 60)
    # Fold 1: train [0, 55), gap [55, 60), test [60, 75)
    assert len(slices) == 2
    assert slices[0][1:] == (40, 45, 60)
    assert slices[1][1:] == (55, 60, 75)
    assert slices[0][0].train_start == bars[0].timestamp
    assert slices[1][0].test_end == bars[74].timestamp
    assert slices[1][0].test_end < bars[80].timestamp  # sealed holdout untouched

    with pytest.raises(ValueError, match="Not enough usable bars"):
        generate_expanding_wfo_slices(
            bars[:30],
            initial_train_bars=25,
            purge_gap_bars=5,
            test_bars=10,
        )


def test_expanding_wfo_selects_best_candidate_and_never_touches_sealed_holdout() -> None:
    bars = _bars(120)
    sealed_cutoff_ts = bars[100].timestamp
    seen_timestamps: list[datetime] = []

    def strong_runner(
        slice_bars: Sequence[BacktestBar],
        params: Mapping[str, object],
        _cfg: BacktestConfig,
        _meta: InstrumentMetadata,
    ) -> StrategyRunOutput:
        seen_timestamps.extend(b.timestamp for b in slice_bars)
        is_good = params.get("mode") == "good"
        trades: list[SimulatedTradeRecord] = []
        bar_rets: list[float] = []
        for idx, bar in enumerate(slice_bars[::4]):
            if is_good:
                pnl = Decimal(260) if idx % 5 != 0 else Decimal(-60)
                bar_rets.append(0.012 if idx % 5 != 0 else -0.002)
            else:
                pnl = Decimal(-120) if idx % 3 != 0 else Decimal(80)
                bar_rets.append(-0.008 if idx % 3 != 0 else 0.004)
            trades.append(_make_trade(bar.timestamp, pnl))
        return StrategyRunOutput(
            trades=tuple(trades),
            bars_processed=len(slice_bars),
            bars_in_position=len(slice_bars) // 2,
            bar_returns=tuple(bar_rets),
        )

    binance = build_default_fee_registry().get_profile("binanceusdm")
    bt_cfg = BacktestConfig(initial_equity_usdt=Decimal(10000), fee_profile=binance)
    wfo_cfg = WFOConfig(
        initial_train_bars=40,
        purge_gap_bars=5,
        test_bars=20,
        sealed_holdout_bars=20,
        min_mean_wfe=Decimal("0.5"),
        min_dsr=Decimal("0.80"),
    )
    evaluator = ExpandingWalkForwardEvaluator(wfo_cfg)
    result = evaluator.run(
        bars,
        metadata=_meta(),
        backtest_config=bt_cfg,
        parameter_grid=[{"mode": "bad"}, {"mode": "good"}],
        strategy_runner=strong_runner,
    )

    assert all(ts < sealed_cutoff_ts for ts in seen_timestamps)
    assert result.total_slices == 2
    assert all(s.best_parameters == {"mode": "good"} for s in result.slices)
    assert result.aggregated_oos_metrics.net_profit_usdt > Decimal(0)
    assert result.mean_wfe is not None and result.mean_wfe >= Decimal("0.5")
    assert result.deflated_sharpe_ratio is not None
    assert len(result.cost_stress_ladder) == 4
    assert result.is_overfit is False


def test_expanding_wfo_flags_overfit_when_oos_collapses() -> None:
    bars = _bars(100)

    def overfit_runner(
        slice_bars: Sequence[BacktestBar],
        _params: Mapping[str, object],
        _cfg: BacktestConfig,
        _meta: InstrumentMetadata,
    ) -> StrategyRunOutput:
        # Train slices start at bar 0; test slices start later -> simulate classic IS/OOS collapse
        is_train = slice_bars[0].timestamp == bars[0].timestamp
        pnl = Decimal(250) if is_train else Decimal(-150)
        rets = (
            tuple(0.015 if i % 4 != 0 else -0.002 for i in range(10))
            if is_train
            else tuple(-0.012 if i % 4 != 0 else 0.003 for i in range(10))
        )
        trades = tuple(_make_trade(b.timestamp, pnl) for b in slice_bars[:4])
        return StrategyRunOutput(
            trades=trades,
            bars_processed=len(slice_bars),
            bars_in_position=len(slice_bars) // 2,
            bar_returns=rets,
        )

    binance = build_default_fee_registry().get_profile("binanceusdm")
    bt_cfg = BacktestConfig(initial_equity_usdt=Decimal(10000), fee_profile=binance)
    wfo_cfg = WFOConfig(initial_train_bars=40, purge_gap_bars=4, test_bars=20)

    result = ExpandingWalkForwardEvaluator(wfo_cfg).run(
        bars,
        metadata=_meta(),
        backtest_config=bt_cfg,
        parameter_grid=[{"mode": "overfit"}],
        strategy_runner=overfit_runner,
    )
    assert result.is_overfit is True
    assert "REJECTED" in result.verdict_notes
    assert result.aggregated_oos_metrics.net_profit_usdt < Decimal(0)

    with pytest.raises(ValueError, match="parameter_grid"):
        ExpandingWalkForwardEvaluator(wfo_cfg).run(
            bars,
            metadata=_meta(),
            backtest_config=bt_cfg,
            parameter_grid=[],
            strategy_runner=overfit_runner,
        )