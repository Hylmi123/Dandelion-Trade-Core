from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.adapters.ccxt_futures import InstrumentMetadata
from src.backtest import (
    BacktestBar,
    BacktestConfig,
    FootprintBarStats,
    SimulatedExecutionOutcome,
    SimulatedPosition,
    WFOSlice,
)
from src.execution.multi_account_allocator import StrategySleeve
from src.fees import build_default_fee_registry
from src.models.schemas import Candle, OrderSide, OrderbookLevel, OrderbookSnapshot

_TS = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)


def _candle() -> Candle:
    return Candle(
        symbol="BTC/USDT:USDT",
        timeframe="1h",
        timestamp=_TS,
        open=50000.0,
        high=50500.0,
        low=49500.0,
        close=50200.0,
        volume=120.0,
    )


def test_enriched_backtest_bar_full_initialization() -> None:
    candle = _candle()
    ob = OrderbookSnapshot(
        symbol="BTC/USDT:USDT",
        timestamp=_TS,
        bids=(OrderbookLevel(price=50195.0, quantity=5.0),),
        asks=(OrderbookLevel(price=50205.0, quantity=5.0),),
    )
    fp = FootprintBarStats(
        delta_norm=Decimal("0.45"),
        cvd_divergence=True,
        relative_poc=Decimal("0.70"),
        vah_price=Decimal("50400"),
        val_price=Decimal("49800"),
        stacked_imbalance_buy_count=3,
        absorption_detected=False,
    )
    bar = BacktestBar(
        candle=candle,
        mark_price=Decimal("50202"),
        index_price=Decimal("50198"),
        funding_rate=Decimal("0.0001"),
        funding_interval_hours=8,
        open_interest_usdt=Decimal("500000000"),
        orderbook=ob,
        footprint=fp,
        macro_event_active=True,
    )

    assert bar.timestamp == _TS
    assert bar.symbol == "BTC/USDT:USDT"
    assert bar.mark_price == Decimal("50202")
    assert bar.footprint is not None
    assert bar.footprint.stacked_imbalance_buy_count == 3
    assert bar.macro_event_active is True


def test_backtest_bar_symbol_mismatch_and_interval_validation() -> None:
    candle = _candle()
    mismatched_ob = OrderbookSnapshot(
        symbol="ETH/USDT:USDT",
        timestamp=_TS,
        bids=(OrderbookLevel(price=3000.0, quantity=10.0),),
        asks=(OrderbookLevel(price=3005.0, quantity=10.0),),
    )
    with pytest.raises(ValueError, match="symbol"):
        BacktestBar(candle=candle, mark_price=Decimal("50000"), orderbook=mismatched_ob)

    with pytest.raises(ValueError, match="divide 24"):
        BacktestBar(
            candle=candle,
            mark_price=Decimal("50000"),
            funding_interval_hours=7,
        )


def test_wfo_slice_validation_and_purging_gap() -> None:
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    t1 = t0 + timedelta(days=90)
    gap = t1 + timedelta(days=7)
    t2 = gap + timedelta(days=30)

    slice_valid = WFOSlice(
        slice_index=0,
        train_start=t0,
        train_end=t1,
        purge_gap_end=gap,
        test_end=t2,
    )
    assert slice_valid.slice_index == 0
    assert slice_valid.purge_gap_end > slice_valid.train_end

    with pytest.raises(ValueError, match="Invalid slice ordering"):
        WFOSlice(
            slice_index=1,
            train_start=t0,
            train_end=t2,  # inverted train_end > test_end
            purge_gap_end=gap,
            test_end=t1,
        )


def test_backtest_config_and_simulated_position_models() -> None:
    registry = build_default_fee_registry()
    binance = registry.get_profile("binanceusdm")

    cfg = BacktestConfig(
        initial_equity_usdt=Decimal("25000"),
        fee_profile=binance,
        touch_through_ticks=2,
    )
    assert cfg.initial_equity_usdt == Decimal("25000")
    assert cfg.touch_through_ticks == 2

    pos = SimulatedPosition(
        symbol="BTC/USDT:USDT",
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SWING,
        entry_timestamp=_TS,
        entry_price=Decimal("50000"),
        initial_quantity=Decimal("0.5"),
        remaining_quantity=Decimal("0.5"),
        initial_stop_loss=Decimal("49000"),
        current_stop_loss=Decimal("49000"),
        take_profit_price=Decimal("52000"),
        best_favorable_price=Decimal("50000"),
        worst_adverse_price=Decimal("50000"),
    )
    assert pos.remaining_quantity == Decimal("0.5")
    assert pos.bars_held == 0