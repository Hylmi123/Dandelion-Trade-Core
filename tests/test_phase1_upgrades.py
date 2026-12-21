from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from src.engine import StrategyProfile, WeightedScoringEngine
from src.execution import PaperExecutionConfig, PaperTradingExecutor
from src.models.schemas import (
    Candle,
    IndicatorPayload,
    MarketType,
    OrderbookLevel,
    OrderbookSnapshot,
    OrderSide,
    OrderStatus,
    PositionSizingResult,
    RuleOperator,
    ScoringRule,
    SignalAction,
    SignalDecision,
    StrategyRegime,
)
from src.risk import LiquidityAwarePositionSizer, RiskConfig

_UTC_TS = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)


def test_schemas_enforce_utc_and_orderbook_sorting() -> None:
    naive_ts = datetime(2026, 12, 21, 12, 0, 0)
    with pytest.raises(ValueError, match="UTC"):
        Candle(
            symbol="BTC/USDT:USDT",
            timeframe="1m",
            timestamp=naive_ts,
            open=100.0,
            high=105.0,
            low=99.0,
            close=102.0,
            volume=10.0,
        )

    with pytest.raises(ValueError, match="descending"):
        OrderbookSnapshot(
            symbol="BTC/USDT:USDT",
            timestamp=_UTC_TS,
            bids=(
                OrderbookLevel(price=99.0, quantity=1.0),
                OrderbookLevel(price=100.0, quantity=1.0),
            ),
            asks=(OrderbookLevel(price=101.0, quantity=1.0),),
        )

    with pytest.raises(ValueError, match="ascending"):
        OrderbookSnapshot(
            symbol="BTC/USDT:USDT",
            timestamp=_UTC_TS,
            bids=(OrderbookLevel(price=100.0, quantity=1.0),),
            asks=(
                OrderbookLevel(price=102.0, quantity=1.0),
                OrderbookLevel(price=101.0, quantity=1.0),
            ),
        )


def test_scoring_engine_blocks_short_contradictions_and_clamps_score() -> None:
    with pytest.raises(ValueError, match="MOMENTUM_BREAKOUT SHORT"):
        StrategyProfile(
            profile_id="bad_short_breakout",
            name="Bad Short Breakout",
            regime=StrategyRegime.MOMENTUM_BREAKOUT,
            direction="SHORT",
            activation_threshold=70.0,
            rules=(
                ScoringRule(
                    rule_id="r1",
                    description="Overbought RSI in breakdown short",
                    regime=StrategyRegime.MOMENTUM_BREAKOUT,
                    direction="SHORT",
                    metric="rsi_14",
                    operator=RuleOperator.GTE,
                    threshold_min=70.0,
                    weight=50.0,
                ),
            ),
        )

    with pytest.raises(ValueError, match="MEAN_REVERSION SHORT"):
        StrategyProfile(
            profile_id="bad_short_mr",
            name="Bad Short Mean Reversion",
            regime=StrategyRegime.MEAN_REVERSION,
            direction="SHORT",
            activation_threshold=70.0,
            rules=(
                ScoringRule(
                    rule_id="r2",
                    description="Oversold RSI in mean reversion short",
                    regime=StrategyRegime.MEAN_REVERSION,
                    direction="SHORT",
                    metric="rsi_14",
                    operator=RuleOperator.LTE,
                    threshold_min=30.0,
                    weight=50.0,
                ),
            ),
        )

    # Tiny weight sum overshoot within tolerance (100.0000005) must clamp cleanly to 100.0
    profile = StrategyProfile(
        profile_id="clamp_test",
        name="Clamp Test",
        regime=StrategyRegime.TREND_PULLBACK,
        direction="LONG",
        activation_threshold=75.0,
        rules=(
            ScoringRule(
                rule_id="r_a",
                description="Rule A",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="LONG",
                metric="adx_14",
                operator=RuleOperator.GTE,
                threshold_min=20.0,
                weight=50.0000002,
            ),
            ScoringRule(
                rule_id="r_b",
                description="Rule B",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="LONG",
                metric="rsi_14",
                operator=RuleOperator.GTE,
                threshold_min=40.0,
                weight=50.0000002,
            ),
        ),
    )
    payload = IndicatorPayload(
        symbol="BTC/USDT:USDT",
        timestamp=_UTC_TS,
        candle_count=200,
        close_price=50000.0,
        adx_14=30.0,
        rsi_14=45.0,
        available_ask_liquidity_usdt=100000.0,
        available_bid_liquidity_usdt=100000.0,
    )
    decision = WeightedScoringEngine(profile).evaluate(payload)
    assert decision.total_score == 100.0
    assert decision.action == SignalAction.BUY


def test_position_sizer_max_leverage_exit_liquidity_and_decimal_floor() -> None:
    # Tight ATR (50 on 50000 = 0.1%) -> SL = 100 (0.2%) -> risk notional = 50,000 (5x)
    # max_leverage=2.0 caps requested notional at 20,000!
    cfg = RiskConfig(
        account_equity_usdt=10000.0,
        max_risk_per_trade_pct=0.01,
        atr_sl_multiplier=2.0,
        atr_tp_multiplier=3.0,
        max_leverage=2.0,
        use_conservative_exit_liquidity=True,
    )
    sizer = LiquidityAwarePositionSizer(cfg)
    decision = SignalDecision(
        decision_id=uuid4(),
        market_type=MarketType.CEX_PERPETUAL_FUTURES,
        symbol="BTC/USDT:USDT",
        timestamp=_UTC_TS,
        regime=StrategyRegime.TREND_PULLBACK,
        action=SignalAction.BUY,
        total_score=90.0,
        activation_threshold=75.0,
        breakdown=(),
    )
    payload = IndicatorPayload(
        symbol="BTC/USDT:USDT",
        timestamp=_UTC_TS,
        candle_count=250,
        close_price=50000.0,
        atr_14=50.0,
        available_ask_liquidity_usdt=1_000_000.0,
        available_bid_liquidity_usdt=200_000.0,  # conservative exit cap = 5% of 200k = 10,000
    )
    res = sizer.calculate_position_size(decision, payload, quantity_step=0.001)
    assert res.approved is True
    assert res.requested_notional_usdt == pytest.approx(20000.0)
    assert res.liquidity_cap_usdt == pytest.approx(10000.0)
    assert res.capped_by_liquidity is True
    assert res.approved_notional_usdt == pytest.approx(10000.0)
    assert res.approved_quantity == pytest.approx(0.2)


def test_paper_executor_maker_tp_no_slippage_and_heavier_sl_slippage() -> None:
    cfg = PaperExecutionConfig(
        initial_balance_usdt=10000.0,
        slippage_bps=2.0,
        stop_loss_slippage_bps=10.0,
        apply_slippage_to_maker_tp=False,
    )
    executor = PaperTradingExecutor(cfg)
    decision = SignalDecision(
        decision_id=uuid4(),
        market_type=MarketType.CEX_PERPETUAL_FUTURES,
        symbol="BTC/USDT:USDT",
        timestamp=_UTC_TS,
        regime=StrategyRegime.TREND_PULLBACK,
        action=SignalAction.BUY,
        total_score=85.0,
        activation_threshold=75.0,
        breakdown=(),
    )
    sizing = PositionSizingResult(
        approved=True,
        side=OrderSide.LONG,
        entry_price=50000.0,
        stop_loss_price=49000.0,
        take_profit_price=51000.0,
        requested_notional_usdt=5000.0,
        approved_notional_usdt=5000.0,
        approved_quantity=0.1,
        liquidity_cap_usdt=20000.0,
        capped_by_liquidity=False,
    )
    executor.submit_order(decision, sizing)
    closed = executor.on_candle(
        Candle(
            symbol="BTC/USDT:USDT",
            timeframe="1m",
            timestamp=_UTC_TS + timedelta(minutes=1),
            open=50200.0,
            high=51200.0,
            low=49800.0,
            close=51100.0,
            volume=50.0,
        )
    )
    assert len(closed) == 1
    assert closed[0].status == OrderStatus.CLOSED_TP
    assert closed[0].exit_price == pytest.approx(51000.0)  # zero slippage on maker TP

    # Now test heavier stop-loss slippage (10 bps)
    decision_sl = decision.model_copy(
        update={"decision_id": uuid4(), "timestamp": _UTC_TS + timedelta(minutes=2)}
    )
    executor.submit_order(decision_sl, sizing)
    closed_sl = executor.on_candle(
        Candle(
            symbol="BTC/USDT:USDT",
            timeframe="1m",
            timestamp=_UTC_TS + timedelta(minutes=3),
            open=49900.0,
            high=50000.0,
            low=48900.0,
            close=48950.0,
            volume=50.0,
        )
    )
    assert len(closed_sl) == 1
    assert closed_sl[0].status == OrderStatus.CLOSED_SL
    assert closed_sl[0].exit_price == pytest.approx(49000.0 * (1.0 - 0.0010))