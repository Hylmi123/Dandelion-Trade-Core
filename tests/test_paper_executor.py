from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from src.execution import (
    PaperExecutionConfig,
    PaperPerformanceSummary,
    PaperTradingExecutor,
)
from src.models.schemas import (
    Candle,
    MarketType,
    OrderSide,
    OrderStatus,
    PaperOrder,
    PositionSizingResult,
    SignalAction,
    SignalDecision,
    StrategyRegime,
)


def _make_decision(
    *,
    symbol: str = "BTC/USDT:USDT",
    action: SignalAction = SignalAction.BUY,
    regime: StrategyRegime = StrategyRegime.TREND_PULLBACK,
    timestamp: datetime | None = None,
    total_score: float = 85.0,
    activation_threshold: float = 75.0,
) -> SignalDecision:
    return SignalDecision(
        decision_id=uuid4(),
        market_type=MarketType.CEX_PERPETUAL_FUTURES,
        symbol=symbol,
        timestamp=timestamp or datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc),
        regime=regime,
        action=action,
        total_score=total_score,
        activation_threshold=activation_threshold,
        breakdown=(),
        rejection_reason=None,
    )


def _make_sizing(
    *,
    approved: bool = True,
    side: OrderSide = OrderSide.LONG,
    entry_price: float = 50000.0,
    stop_loss_price: float = 49000.0,
    take_profit_price: float = 51500.0,
    approved_quantity: float = 0.1,
    approved_notional_usdt: float = 5000.0,
    liquidity_cap_usdt: float = 25000.0,
    capped_by_liquidity: bool = False,
) -> PositionSizingResult:
    return PositionSizingResult(
        approved=approved,
        side=side,
        entry_price=entry_price,
        stop_loss_price=stop_loss_price,
        take_profit_price=take_profit_price,
        requested_notional_usdt=approved_notional_usdt,
        approved_notional_usdt=approved_notional_usdt,
        approved_quantity=approved_quantity,
        liquidity_cap_usdt=liquidity_cap_usdt,
        capped_by_liquidity=capped_by_liquidity,
        rejection_reason=None if approved else "Position rejected by risk sizer.",
    )


def _make_candle(
    *,
    symbol: str = "BTC/USDT:USDT",
    timeframe: str = "1m",
    timestamp: datetime,
    open_price: float,
    high_price: float,
    low_price: float,
    close_price: float,
    volume: float = 100.0,
) -> Candle:
    return Candle(
        symbol=symbol,
        timeframe=timeframe,
        timestamp=timestamp,
        open=open_price,
        high=high_price,
        low=low_price,
        close=close_price,
        volume=volume,
    )


def test_long_cycle_to_take_profit_exact_fees_slippage_and_pnl() -> None:
    initial_balance = 10000.0
    taker_fee = 0.0005
    maker_fee = 0.0002
    slippage_bps = 2.0
    slip = slippage_bps / 10_000.0  # 0.0002

    config = PaperExecutionConfig(
        initial_balance_usdt=initial_balance,
        taker_fee_rate=taker_fee,
        maker_fee_rate=maker_fee,
        slippage_bps=slippage_bps,
        allow_multiple_open_per_symbol=False,
    )
    executor = PaperTradingExecutor(config)

    entry_ts = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
    tp_ts = entry_ts + timedelta(minutes=1)

    entry_price = 50000.0
    sl_price = 49000.0
    tp_price = 51500.0
    qty = 0.1

    decision = _make_decision(action=SignalAction.BUY, timestamp=entry_ts)
    sizing = _make_sizing(
        approved=True,
        side=OrderSide.LONG,
        entry_price=entry_price,
        stop_loss_price=sl_price,
        take_profit_price=tp_price,
        approved_quantity=qty,
        approved_notional_usdt=entry_price * qty,
    )

    opened = executor.submit_order(decision, sizing)
    expected_exec_entry = entry_price * (1.0 + slip)
    expected_entry_fee = (expected_exec_entry * qty) * taker_fee

    assert opened.status == OrderStatus.OPEN
    assert opened.side == OrderSide.LONG
    assert opened.entry_price == pytest.approx(expected_exec_entry)
    assert opened.notional_usdt == pytest.approx(expected_exec_entry * qty)
    assert opened.entry_fee_usdt == pytest.approx(expected_entry_fee)
    assert len(executor.get_open_orders()) == 1

    # No exit on intermediate bar
    mid_candle = _make_candle(
        timestamp=entry_ts + timedelta(seconds=30),
        open_price=50100.0,
        high_price=50800.0,
        low_price=49600.0,
        close_price=50500.0,
    )
    assert executor.on_candle(mid_candle) == []
    assert len(executor.get_open_orders()) == 1

    # TP hit on next candle
    tp_candle = _make_candle(
        timestamp=tp_ts,
        open_price=50500.0,
        high_price=51600.0,
        low_price=50400.0,
        close_price=51400.0,
    )
    closed_list = executor.on_candle(tp_candle)

    assert len(closed_list) == 1
    closed = closed_list[0]
    assert isinstance(closed, PaperOrder)
    assert closed.status == OrderStatus.CLOSED_TP
    assert closed.exit_timestamp == tp_ts

    expected_exec_exit = tp_price * (1.0 - slip)
    expected_exit_fee = (expected_exec_exit * qty) * maker_fee
    expected_realized_pnl = (
        ((expected_exec_exit - expected_exec_entry) * qty)
        - expected_entry_fee
        - expected_exit_fee
    )
    expected_balance = initial_balance + expected_realized_pnl

    assert closed.exit_price == pytest.approx(expected_exec_exit)
    assert closed.exit_fee_usdt == pytest.approx(expected_exit_fee)
    assert closed.realized_pnl_usdt == pytest.approx(expected_realized_pnl)
    assert len(executor.get_open_orders()) == 0
    assert len(executor.get_closed_orders()) == 1

    summary = executor.get_performance_summary()
    assert summary.current_balance_usdt == pytest.approx(expected_balance)
    assert summary.peak_balance_usdt == pytest.approx(expected_balance)
    assert summary.max_drawdown_pct == pytest.approx(0.0)
    assert summary.total_realized_pnl_usdt == pytest.approx(expected_realized_pnl)
    assert summary.total_fees_paid_usdt == pytest.approx(expected_entry_fee + expected_exit_fee)


def test_short_cycle_to_stop_loss_exact_fees_slippage_and_drawdown() -> None:
    initial_balance = 10000.0
    taker_fee = 0.0005
    maker_fee = 0.0002
    slippage_bps = 5.0
    slip = slippage_bps / 10_000.0  # 0.0005

    config = PaperExecutionConfig(
        initial_balance_usdt=initial_balance,
        taker_fee_rate=taker_fee,
        maker_fee_rate=maker_fee,
        slippage_bps=slippage_bps,
        allow_multiple_open_per_symbol=False,
    )
    executor = PaperTradingExecutor(config)

    entry_ts = datetime(2026, 12, 14, 13, 0, 0, tzinfo=timezone.utc)
    sl_ts = entry_ts + timedelta(minutes=2)

    entry_price = 40000.0
    sl_price = 40800.0
    tp_price = 38800.0
    qty = 0.25

    decision = _make_decision(action=SignalAction.SELL, timestamp=entry_ts)
    sizing = _make_sizing(
        approved=True,
        side=OrderSide.SHORT,
        entry_price=entry_price,
        stop_loss_price=sl_price,
        take_profit_price=tp_price,
        approved_quantity=qty,
        approved_notional_usdt=entry_price * qty,
    )

    opened = executor.submit_order(decision, sizing)
    expected_exec_entry = entry_price * (1.0 - slip)
    expected_entry_fee = (expected_exec_entry * qty) * taker_fee

    assert opened.status == OrderStatus.OPEN
    assert opened.side == OrderSide.SHORT
    assert opened.entry_price == pytest.approx(expected_exec_entry)
    assert opened.entry_fee_usdt == pytest.approx(expected_entry_fee)

    sl_candle = _make_candle(
        timestamp=sl_ts,
        open_price=40100.0,
        high_price=40900.0,
        low_price=39900.0,
        close_price=40750.0,
    )
    closed_list = executor.on_candle(sl_candle)

    assert len(closed_list) == 1
    closed = closed_list[0]
    assert closed.status == OrderStatus.CLOSED_SL
    assert closed.exit_timestamp == sl_ts

    expected_exec_exit = sl_price * (1.0 + slip)
    expected_exit_fee = (expected_exec_exit * qty) * taker_fee
    expected_realized_pnl = (
        ((expected_exec_entry - expected_exec_exit) * qty)
        - expected_entry_fee
        - expected_exit_fee
    )
    assert expected_realized_pnl < 0.0

    expected_balance = initial_balance + expected_realized_pnl
    expected_peak = initial_balance
    expected_dd_pct = ((expected_peak - expected_balance) / expected_peak) * 100.0

    assert closed.exit_price == pytest.approx(expected_exec_exit)
    assert closed.exit_fee_usdt == pytest.approx(expected_exit_fee)
    assert closed.realized_pnl_usdt == pytest.approx(expected_realized_pnl)

    summary = executor.get_performance_summary()
    assert summary.current_balance_usdt == pytest.approx(expected_balance)
    assert summary.peak_balance_usdt == pytest.approx(expected_peak)
    assert summary.max_drawdown_pct == pytest.approx(expected_dd_pct)
    assert summary.losing_trades == 1
    assert summary.winning_trades == 0


def test_intrabar_worst_case_sl_wins_when_both_sl_and_tp_touched() -> None:
    executor = PaperTradingExecutor(
        PaperExecutionConfig(
            initial_balance_usdt=10000.0,
            taker_fee_rate=0.0005,
            maker_fee_rate=0.0002,
            slippage_bps=2.0,
        )
    )
    entry_ts = datetime(2026, 12, 14, 14, 0, 0, tzinfo=timezone.utc)
    decision = _make_decision(action=SignalAction.BUY, timestamp=entry_ts)
    sizing = _make_sizing(
        approved=True,
        side=OrderSide.LONG,
        entry_price=50000.0,
        stop_loss_price=49000.0,
        take_profit_price=51500.0,
        approved_quantity=0.1,
        approved_notional_usdt=5000.0,
    )
    executor.submit_order(decision, sizing)

    # Single candle touches both SL (low=48800 <= 49000) and TP (high=52000 >= 51500)
    ambiguous_candle = _make_candle(
        timestamp=entry_ts + timedelta(minutes=1),
        open_price=50000.0,
        high_price=52000.0,
        low_price=48800.0,
        close_price=50200.0,
    )
    closed_list = executor.on_candle(ambiguous_candle)

    assert len(closed_list) == 1
    assert closed_list[0].status == OrderStatus.CLOSED_SL


def test_idempotency_and_order_submission_validation_errors() -> None:
    executor = PaperTradingExecutor(
        PaperExecutionConfig(
            initial_balance_usdt=10000.0,
            allow_multiple_open_per_symbol=False,
        )
    )
    ts = datetime(2026, 12, 14, 15, 0, 0, tzinfo=timezone.utc)

    # 1. Unapproved sizing rejected
    unapproved_decision = _make_decision(timestamp=ts)
    unapproved_sizing = _make_sizing(approved=False, approved_quantity=0.0, approved_notional_usdt=0.0)
    with pytest.raises(ValueError):
        executor.submit_order(unapproved_decision, unapproved_sizing)

    # 2. Valid order opens position
    valid_decision = _make_decision(symbol="BTC/USDT:USDT", timestamp=ts)
    valid_sizing = _make_sizing(
        approved=True,
        side=OrderSide.LONG,
        entry_price=50000.0,
        stop_loss_price=49000.0,
        take_profit_price=51500.0,
        approved_quantity=0.1,
        approved_notional_usdt=5000.0,
    )
    executor.submit_order(valid_decision, valid_sizing)

    # 3. Duplicate decision_id rejected
    with pytest.raises(ValueError):
        executor.submit_order(valid_decision, valid_sizing)

    # 4. Second open order on same symbol rejected when allow_multiple_open_per_symbol=False
    second_decision_same_symbol = _make_decision(
        symbol="BTC/USDT:USDT",
        timestamp=ts + timedelta(minutes=1),
    )
    with pytest.raises(ValueError):
        executor.submit_order(second_decision_same_symbol, valid_sizing)


def test_performance_summary_mixed_wins_and_losses() -> None:
    config = PaperExecutionConfig(
        initial_balance_usdt=10000.0,
        taker_fee_rate=0.0005,
        maker_fee_rate=0.0002,
        slippage_bps=0.0,
        allow_multiple_open_per_symbol=False,
    )
    executor = PaperTradingExecutor(config)
    base_ts = datetime(2026, 12, 14, 16, 0, 0, tzinfo=timezone.utc)

    # Trade 1: LONG -> TP (+150 gross - fees)
    d1 = _make_decision(action=SignalAction.BUY, timestamp=base_ts)
    s1 = _make_sizing(
        approved=True,
        side=OrderSide.LONG,
        entry_price=50000.0,
        stop_loss_price=49500.0,
        take_profit_price=51500.0,
        approved_quantity=0.1,
        approved_notional_usdt=5000.0,
    )
    o1 = executor.submit_order(d1, s1)
    c1 = executor.on_candle(
        _make_candle(
            timestamp=base_ts + timedelta(minutes=1),
            open_price=50200.0,
            high_price=51600.0,
            low_price=50100.0,
            close_price=51400.0,
        )
    )[0]

    # Trade 2: LONG -> SL (-50 gross - fees)
    d2 = _make_decision(action=SignalAction.BUY, timestamp=base_ts + timedelta(minutes=2))
    s2 = _make_sizing(
        approved=True,
        side=OrderSide.LONG,
        entry_price=50000.0,
        stop_loss_price=49500.0,
        take_profit_price=51500.0,
        approved_quantity=0.1,
        approved_notional_usdt=5000.0,
    )
    o2 = executor.submit_order(d2, s2)
    c2 = executor.on_candle(
        _make_candle(
            timestamp=base_ts + timedelta(minutes=3),
            open_price=49900.0,
            high_price=50000.0,
            low_price=49400.0,
            close_price=49550.0,
        )
    )[0]

    summary = executor.get_performance_summary()
    assert isinstance(summary, PaperPerformanceSummary)
    assert summary.initial_balance_usdt == pytest.approx(10000.0)
    assert summary.total_trades == 2
    assert summary.winning_trades == 1
    assert summary.losing_trades == 1
    assert summary.win_rate_pct == pytest.approx(50.0)

    expected_total_pnl = c1.realized_pnl_usdt + c2.realized_pnl_usdt
    expected_total_fees = (
        o1.entry_fee_usdt + c1.exit_fee_usdt + o2.entry_fee_usdt + c2.exit_fee_usdt
    )
    expected_peak = 10000.0 + c1.realized_pnl_usdt
    expected_current = 10000.0 + expected_total_pnl
    expected_dd_pct = ((expected_peak - expected_current) / expected_peak) * 100.0

    assert summary.total_realized_pnl_usdt == pytest.approx(expected_total_pnl)
    assert summary.total_fees_paid_usdt == pytest.approx(expected_total_fees)
    assert summary.current_balance_usdt == pytest.approx(expected_current)
    assert summary.peak_balance_usdt == pytest.approx(expected_peak)
    assert summary.max_drawdown_pct == pytest.approx(expected_dd_pct)
