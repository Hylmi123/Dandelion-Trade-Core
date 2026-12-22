from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.engine.scoring_engine import build_default_trend_pullback_profile
from src.execution.paper_executor import PaperExecutionConfig
from src.models.schemas import (
    Candle,
    OrderbookLevel,
    OrderbookSnapshot,
    OrderStatus,
    SignalAction,
)
from src.pipeline import DeterministicTradingPipeline, PipelineStepResult
from src.risk.position_sizer import RiskConfig


def _build_trending_candles(
    count: int,
    *,
    symbol: str = "BTC/USDT:USDT",
    timeframe: str = "1m",
    start_ts: datetime | None = None,
    step_seconds: int = 60,
    start_price: float = 40000.0,
    drift_per_bar: float = 55.0,
) -> list[Candle]:
    base_time = start_ts or datetime(2026, 12, 14, 0, 0, 0, tzinfo=UTC)
    candles: list[Candle] = []
    for i in range(count):
        close_p = start_price + (i * drift_per_bar)
        open_p = close_p - 25.0
        high_p = close_p + 120.0
        low_p = close_p - 120.0
        volume = 150.0 + (i % 10) * 10.0
        candles.append(
            Candle(
                symbol=symbol,
                timeframe=timeframe,
                timestamp=base_time + timedelta(seconds=i * step_seconds),
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=volume,
            )
        )
    return candles


def _build_pullback_candles(
    count: int,
    *,
    symbol: str = "BTC/USDT:USDT",
    timeframe: str = "1m",
    start_ts: datetime | None = None,
    step_seconds: int = 60,
    start_price: float = 40000.0,
    drift_per_bar: float = 55.0,
    pullback_close: float | None = None,
) -> list[Candle]:
    candles = _build_trending_candles(
        count,
        symbol=symbol,
        timeframe=timeframe,
        start_ts=start_ts,
        step_seconds=step_seconds,
        start_price=start_price,
        drift_per_bar=drift_per_bar,
    )
    if pullback_close is not None and len(candles) > 0:
        last = candles[-1]
        candles[-1] = Candle(
            symbol=last.symbol,
            timeframe=last.timeframe,
            timestamp=last.timestamp,
            open=last.open,
            high=max(last.high, pullback_close + 80.0),
            low=min(last.low, pullback_close - 80.0),
            close=pullback_close,
            volume=last.volume,
        )
    return candles


def _build_orderbook(
    *,
    symbol: str = "BTC/USDT:USDT",
    timestamp: datetime,
    mid_price: float,
    bid_qty: float = 10.0,
    ask_qty: float = 20.0,
) -> OrderbookSnapshot:
    bid_price = mid_price - 1.0
    ask_price = mid_price + 1.0
    return OrderbookSnapshot(
        symbol=symbol,
        timestamp=timestamp,
        bids=(
            OrderbookLevel(price=bid_price, quantity=bid_qty),
            OrderbookLevel(price=bid_price - 2.0, quantity=bid_qty),
        ),
        asks=(
            OrderbookLevel(price=ask_price, quantity=ask_qty),
            OrderbookLevel(price=ask_price + 2.0, quantity=ask_qty),
        ),
    )


def _find_pullback_buy_setup(
    base_count: int = 215,
    *,
    bid_qty: float = 10.0,
    ask_qty: float = 20.0,
) -> tuple[list[Candle], OrderbookSnapshot]:
    profile = build_default_trend_pullback_profile()
    risk_cfg = RiskConfig(
        account_equity_usdt=10000.0,
        max_risk_per_trade_pct=0.01,
        atr_sl_multiplier=2.0,
        atr_tp_multiplier=3.0,
        max_orderbook_depth_pct=0.05,
        min_notional_usdt=10.0,
    )
    exec_cfg = PaperExecutionConfig(
        initial_balance_usdt=10000.0,
        taker_fee_rate=0.0005,
        maker_fee_rate=0.0002,
        slippage_bps=1.0,
        allow_multiple_open_per_symbol=False,
    )

    # Search deterministically for a pullback close price that puts RSI(14) into [40.0, 48.0]
    # while keeping close > EMA200 and ADX(14) >= 25.0.
    base_candles = _build_trending_candles(base_count, start_price=35000.0, drift_per_bar=60.0)
    base_high = base_candles[-2].close
    for idx_step in range(1, 200):
        candidate_close = base_high - (idx_step * 35.0)
        if candidate_close <= 36000.0:
            break
        trial_candles = _build_pullback_candles(
            base_count,
            start_price=35000.0,
            drift_per_bar=60.0,
            pullback_close=candidate_close,
        )
        ob = _build_orderbook(
            timestamp=trial_candles[-1].timestamp,
            mid_price=candidate_close,
            bid_qty=bid_qty,
            ask_qty=ask_qty,
        )
        probe_pipeline = DeterministicTradingPipeline(
            profile=profile,
            risk_config=risk_cfg,
            execution_config=exec_cfg,
            quantity_step=0.0001,
        )
        res = probe_pipeline.process_step(trial_candles, orderbook=ob)
        if res.decision.action == SignalAction.BUY and res.opened_order is not None:
            return trial_candles, ob

    raise AssertionError("Failed to find deterministic pullback BUY setup in search range.")


def test_warmup_phase_below_200_candles_holds_without_sizing_or_order() -> None:
    pipeline = DeterministicTradingPipeline(
        profile=build_default_trend_pullback_profile(),
        risk_config=RiskConfig(account_equity_usdt=10000.0),
        execution_config=PaperExecutionConfig(initial_balance_usdt=10000.0),
        quantity_step=0.0001,
    )
    candles_100 = _build_trending_candles(100)
    ob = _build_orderbook(
        timestamp=candles_100[-1].timestamp,
        mid_price=candles_100[-1].close,
    )

    step = pipeline.process_step(candles_100, orderbook=ob)

    assert isinstance(step, PipelineStepResult)
    assert step.indicators.ema_200 is None
    assert step.decision.action == SignalAction.HOLD
    assert step.sizing is None
    assert step.opened_order is None
    assert step.closed_orders == ()


def test_full_e2e_cycle_entry_duplicate_skip_and_take_profit_exit() -> None:
    profile = build_default_trend_pullback_profile()
    risk_cfg = RiskConfig(
        account_equity_usdt=10000.0,
        max_risk_per_trade_pct=0.01,
        atr_sl_multiplier=2.0,
        atr_tp_multiplier=3.0,
        max_orderbook_depth_pct=0.05,
        min_notional_usdt=10.0,
    )
    exec_cfg = PaperExecutionConfig(
        initial_balance_usdt=10000.0,
        taker_fee_rate=0.0005,
        maker_fee_rate=0.0002,
        slippage_bps=1.0,
        allow_multiple_open_per_symbol=False,
    )
    pipeline = DeterministicTradingPipeline(
        profile=profile,
        risk_config=risk_cfg,
        execution_config=exec_cfg,
        quantity_step=0.0001,
    )

    # 1. Entry step (>= 210 bars, BUY triggered)
    entry_candles, entry_ob = _find_pullback_buy_setup(base_count=215, bid_qty=15.0, ask_qty=25.0)
    entry_step = pipeline.process_step(entry_candles, orderbook=entry_ob)

    assert entry_step.decision.action == SignalAction.BUY
    assert entry_step.decision.total_score >= 75.0
    assert entry_step.sizing is not None and entry_step.sizing.approved is True
    assert entry_step.sizing.approved_notional_usdt <= entry_step.sizing.liquidity_cap_usdt + 1e-9
    assert entry_step.opened_order is not None
    assert entry_step.opened_order.status == OrderStatus.OPEN

    opened_order = entry_step.opened_order
    tp_target = opened_order.take_profit_price
    sl_target = opened_order.stop_loss_price
    assert tp_target > opened_order.entry_price > sl_target

    # 2. Next candle still satisfies BUY condition while position is OPEN -> skipped (no duplicate open)
    next_ts = entry_candles[-1].timestamp + timedelta(minutes=1)
    safe_mid_price = (opened_order.entry_price + tp_target) / 2.0
    repeat_open = entry_candles[-1].close
    repeat_close = entry_candles[-1].close
    repeat_buy_candle = Candle(
        symbol=entry_candles[-1].symbol,
        timeframe=entry_candles[-1].timeframe,
        timestamp=next_ts,
        open=repeat_open,
        high=max(repeat_open, repeat_close, safe_mid_price + 20.0),
        low=min(repeat_open, repeat_close, max(sl_target + 50.0, safe_mid_price - 20.0)),
        close=repeat_close,
        volume=150.0,
    )
    repeat_candles = [*entry_candles, repeat_buy_candle]
    repeat_ob = _build_orderbook(
        timestamp=next_ts,
        mid_price=repeat_buy_candle.close,
        bid_qty=15.0,
        ask_qty=25.0,
    )
    repeat_step = pipeline.process_step(repeat_candles, orderbook=repeat_ob)

    assert repeat_step.decision.action == SignalAction.BUY
    assert repeat_step.opened_order is None
    assert len(pipeline.executor.get_open_orders(symbol=opened_order.symbol)) == 1
    assert "skipped" in repeat_step.notes.lower() or "open" in repeat_step.notes.lower()

    # 3. Subsequent candle hits take_profit_price -> closes with CLOSED_TP and positive PnL
    tp_ts = next_ts + timedelta(minutes=1)
    tp_candle = Candle(
        symbol=entry_candles[-1].symbol,
        timeframe=entry_candles[-1].timeframe,
        timestamp=tp_ts,
        open=repeat_buy_candle.close,
        high=tp_target + 150.0,
        low=max(sl_target + 50.0, repeat_buy_candle.close - 30.0),
        close=tp_target + 50.0,
        volume=200.0,
    )
    tp_candles = [*repeat_candles, tp_candle]
    tp_ob = _build_orderbook(
        timestamp=tp_ts,
        mid_price=tp_candle.close,
        bid_qty=15.0,
        ask_qty=25.0,
    )
    exit_step = pipeline.process_step(tp_candles, orderbook=tp_ob)

    assert len(exit_step.closed_orders) == 1
    closed_order = exit_step.closed_orders[0]
    assert closed_order.order_id == opened_order.order_id
    assert closed_order.status == OrderStatus.CLOSED_TP
    assert closed_order.realized_pnl_usdt > 0.0

    summary = pipeline.get_performance_summary()
    assert summary.winning_trades == 1
    assert summary.win_rate_pct == pytest.approx(100.0)
    assert summary.current_balance_usdt > exec_cfg.initial_balance_usdt


def test_pipeline_applies_5_percent_liquidity_cap_on_thin_orderbook() -> None:
    # Thin ask liquidity: e.g., ask price ~ 46,000, qty = 0.02 -> ~920 USDT ask liquidity
    # 5% liquidity cap = ~46 USDT, while risk-based sizing requests thousands of USDT.
    candles, _ = _find_pullback_buy_setup(base_count=215, bid_qty=10.0, ask_qty=0.02)
    thin_ob = _build_orderbook(
        timestamp=candles[-1].timestamp,
        mid_price=candles[-1].close,
        bid_qty=10.0,
        ask_qty=0.02,
    )

    pipeline = DeterministicTradingPipeline(
        profile=build_default_trend_pullback_profile(),
        risk_config=RiskConfig(
            account_equity_usdt=25000.0,
            max_risk_per_trade_pct=0.02,
            atr_sl_multiplier=2.0,
            atr_tp_multiplier=3.0,
            max_orderbook_depth_pct=0.05,
            min_notional_usdt=10.0,
        ),
        execution_config=PaperExecutionConfig(
            initial_balance_usdt=25000.0,
            taker_fee_rate=0.0005,
            maker_fee_rate=0.0002,
            slippage_bps=1.0,
            allow_multiple_open_per_symbol=False,
        ),
        quantity_step=0.0001,
    )

    step = pipeline.process_step(candles, orderbook=thin_ob)

    assert step.decision.action == SignalAction.BUY
    assert step.sizing is not None
    assert step.sizing.approved is True
    assert step.sizing.capped_by_liquidity is True
    assert step.sizing.requested_notional_usdt > step.sizing.liquidity_cap_usdt
    assert step.sizing.approved_notional_usdt <= step.sizing.liquidity_cap_usdt + 1e-9
    assert step.opened_order is not None
    assert step.opened_order.status == OrderStatus.OPEN
