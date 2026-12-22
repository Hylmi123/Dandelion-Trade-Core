from datetime import UTC, datetime, timedelta
from decimal import Decimal

from src.adapters.ccxt_futures import InstrumentMetadata
from src.backtest.models import (
    BacktestBar,
    BacktestConfig,
    FootprintBarStats,
    SimulatedExecutionOutcome,
)
from src.backtest.simulated_exchange import SimulatedPerpExchange
from src.execution.exit_manager import AdaptiveExitManager, ExitManagerConfig
from src.execution.multi_account_allocator import StrategySleeve
from src.fees import ExecutionRole, build_default_fee_registry
from src.models.schemas import Candle, OrderbookLevel, OrderbookSnapshot, OrderSide

_T0 = datetime(2026, 12, 22, 7, 0, 0, tzinfo=UTC)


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


def _bar(
    ts: datetime,
    *,
    open_p: float = 50000.0,
    high_p: float = 50100.0,
    low_p: float = 49900.0,
    close_p: float = 50000.0,
    mark: Decimal = Decimal(50000),
    funding_rate: Decimal = Decimal(0),
    orderbook: OrderbookSnapshot | None = None,
    footprint: FootprintBarStats | None = None,
) -> BacktestBar:
    return BacktestBar(
        candle=Candle(
            symbol="BTC/USDT:USDT",
            timeframe="1h",
            timestamp=ts,
            open=open_p,
            high=high_p,
            low=low_p,
            close=close_p,
            volume=100.0,
        ),
        mark_price=mark,
        funding_rate=funding_rate,
        funding_interval_hours=8,
        orderbook=orderbook,
        footprint=footprint,
    )


def test_maker_touch_through_fill_ttl_and_post_only_cross_reject() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")
    cfg = BacktestConfig(
        initial_equity_usdt=Decimal(10000),
        fee_profile=binance,
        entry_role=ExecutionRole.MAKER,
        touch_through_ticks=1,
    )
    ex = SimulatedPerpExchange(cfg)
    meta = _meta()

    # Crossing the ask on post-only LONG limit is rejected immediately
    ob = OrderbookSnapshot(
        symbol="BTC/USDT:USDT",
        timestamp=_T0,
        bids=(OrderbookLevel(price=49995.0, quantity=5.0),),
        asks=(OrderbookLevel(price=50005.0, quantity=5.0),),
    )
    rejected = ex.submit_entry_order(
        bar=_bar(_T0, orderbook=ob),
        metadata=meta,
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SWING,
        quantity=Decimal("0.1"),
        stop_loss_price=Decimal(49000),
        limit_price=Decimal(50005),
    )
    assert rejected is None

    # Valid resting limit at 50000.0
    pending = ex.submit_entry_order(
        bar=_bar(_T0, orderbook=ob),
        metadata=meta,
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SWING,
        quantity=Decimal("0.1"),
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51000),
        limit_price=Decimal(50000),
        ttl_bars=2,
    )
    assert pending is not None and ex.position is None

    # Exact touch (50000.0) does NOT fill when touch_through_ticks=1
    ex.process_bar(_bar(_T0 + timedelta(minutes=1), low_p=50000.0), meta)
    assert ex.position is None

    # 1 tick through (49999.9) fills at exact limit 50000.0 with maker fee = 1.00 USDT
    ex.process_bar(_bar(_T0 + timedelta(minutes=2), low_p=49999.9), meta)
    assert ex.position is not None
    assert ex.position.entry_price == Decimal("50000.0")
    assert ex.total_fees_paid == Decimal("1.00000")

    # Queue expires after ttl_bars=2 if never penetrated
    ex2 = SimulatedPerpExchange(cfg)
    ex2.submit_entry_order(
        bar=_bar(_T0, orderbook=ob),
        metadata=meta,
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SCALP,
        quantity=Decimal("0.1"),
        stop_loss_price=Decimal(49000),
        limit_price=Decimal(49900),
        ttl_bars=2,
    )
    ex2.process_bar(_bar(_T0 + timedelta(minutes=1), low_p=49950.0), meta)
    ex2.process_bar(_bar(_T0 + timedelta(minutes=2), low_p=49950.0), meta)
    assert ex2.pending_order is None
    assert ex2.position is None


def test_funding_accrual_no_double_charge_and_mark_price_sl() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")
    cfg = BacktestConfig(
        initial_equity_usdt=Decimal(10000),
        fee_profile=binance,
        entry_role=ExecutionRole.TAKER,
        simulated_slippage_bps=Decimal(0),
        record_bar_equity=True,
    )
    ex = SimulatedPerpExchange(cfg)
    meta = _meta()

    ex.submit_entry_order(
        bar=_bar(_T0, mark=Decimal(50000)),
        metadata=meta,
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SWING,
        quantity=Decimal("0.1"),
        stop_loss_price=Decimal(49000),
    )
    # 08:00 UTC settlement: LONG pays 5000 * 0.0005 = 2.50 USDT
    t_fund = _T0 + timedelta(hours=1)
    ex.process_bar(
        _bar(t_fund, low_p=48500.0, mark=Decimal(50000), funding_rate=Decimal("0.0005")),
        meta,
    )
    assert ex.position is not None  # wick low 48500 ignored because mark_price=50000!
    assert ex.total_funding_paid == Decimal("2.50000")

    # Calling again at same 08:00 timestamp does NOT double-charge
    ex.process_bar(
        _bar(t_fund, mark=Decimal(50000), funding_rate=Decimal("0.0005")),
        meta,
    )
    assert ex.total_funding_paid == Decimal("2.50000")

    # Mark price hits SL -> CLOSED_SL
    closed = ex.process_bar(_bar(t_fund + timedelta(hours=1), mark=Decimal(48900)), meta)
    assert len(closed) == 1
    assert closed[0].outcome == SimulatedExecutionOutcome.CLOSED_SL
    assert closed[0].total_funding_usdt == Decimal("2.50000")
    assert ex.position is None
    assert len(ex.equity_curve) == 3


def test_liquidation_and_adaptive_exit_footprint_integration() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")
    cfg = BacktestConfig(
        initial_equity_usdt=Decimal(1000),
        fee_profile=binance,
        entry_role=ExecutionRole.TAKER,
        simulated_slippage_bps=Decimal(0),
        maintenance_margin_pct=Decimal("0.005"),
    )
    ex = SimulatedPerpExchange(cfg)
    meta = _meta()

    # Large notional (1.0 BTC = 50,000) vs 1,000 equity -> drop to 49,000 triggers liquidation
    ex.submit_entry_order(
        bar=_bar(_T0, mark=Decimal(50000)),
        metadata=meta,
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SCALP,
        quantity=Decimal("1.0"),
        stop_loss_price=Decimal(45000),
    )
    liq = ex.process_bar(_bar(_T0 + timedelta(minutes=5), mark=Decimal(49000)), meta)
    assert len(liq) == 1
    assert liq[0].outcome == SimulatedExecutionOutcome.LIQUIDATED

    # AdaptiveExitManager + footprint_exhaustion + force_close_all
    ex2 = SimulatedPerpExchange(
        BacktestConfig(
            initial_equity_usdt=Decimal(10000),
            fee_profile=binance,
            entry_role=ExecutionRole.TAKER,
            exit_role=ExecutionRole.MAKER,
            simulated_slippage_bps=Decimal(0),
        )
    )
    exit_mgr = AdaptiveExitManager(ExitManagerConfig(partial_tp_r=Decimal("1.5")))
    ex2.submit_entry_order(
        bar=_bar(_T0, mark=Decimal(50000)),
        metadata=meta,
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SWING,
        quantity=Decimal("0.1"),
        stop_loss_price=Decimal(49000),
    )
    fp = FootprintBarStats(
        delta_norm=Decimal("-0.35"),
        cvd_divergence=True,
        relative_poc=Decimal("0.85"),
        vah_price=Decimal(51200),
        val_price=Decimal(50600),
    )
    decayed = ex2.process_bar(
        _bar(
            _T0 + timedelta(hours=1),
            open_p=50800.0,
            high_p=51200.0,
            low_p=50700.0,
            close_p=51000.0,
            mark=Decimal(51000),
            footprint=fp,
        ),
        meta,
        exit_manager=exit_mgr,
        atr=Decimal(400),
        ker=Decimal("0.5"),
        roc=Decimal("-0.005"),
    )
    assert len(decayed) == 1
    assert decayed[0].outcome == SimulatedExecutionOutcome.CLOSED_MOMENTUM_DECAY

    # End-of-data force close
    ex2.submit_entry_order(
        bar=_bar(_T0 + timedelta(hours=2), mark=Decimal(51000)),
        metadata=meta,
        side=OrderSide.SHORT,
        sleeve=StrategySleeve.SWING,
        quantity=Decimal("0.1"),
        stop_loss_price=Decimal(52000),
    )
    forced = ex2.force_close_all(_bar(_T0 + timedelta(hours=3), mark=Decimal(50800)))
    assert len(forced) == 1
    assert forced[0].outcome == SimulatedExecutionOutcome.FORCE_CLOSED_END_OF_DATA