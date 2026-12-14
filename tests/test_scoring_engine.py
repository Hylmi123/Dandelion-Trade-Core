from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.engine import (
    StrategyProfile,
    WeightedScoringEngine,
    build_default_trend_pullback_profile,
)
from src.models.schemas import (
    IndicatorPayload,
    MarketType,
    RuleOperator,
    ScoringRule,
    SignalAction,
    StrategyRegime,
)


def _make_payload(
    *,
    symbol: str = "BTC/USDT:USDT",
    close_price: float = 51000.0,
    ema_50: float | None = 50500.0,
    ema_200: float | None = 50000.0,
    rsi_14: float | None = 44.0,
    adx_14: float | None = 30.0,
    atr_14: float | None = 450.0,
    orderbook_imbalance: float | None = 1.5,
    available_ask_liquidity_usdt: float = 120000.0,
    available_bid_liquidity_usdt: float = 180000.0,
    candle_count: int = 250,
) -> IndicatorPayload:
    return IndicatorPayload(
        symbol=symbol,
        timestamp=datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc),
        candle_count=candle_count,
        close_price=close_price,
        ema_50=ema_50,
        ema_200=ema_200,
        rsi_14=rsi_14,
        adx_14=adx_14,
        atr_14=atr_14,
        orderbook_imbalance=orderbook_imbalance,
        available_ask_liquidity_usdt=available_ask_liquidity_usdt,
        available_bid_liquidity_usdt=available_bid_liquidity_usdt,
    )


def test_default_trend_pullback_full_score_buy() -> None:
    profile = build_default_trend_pullback_profile()
    engine = WeightedScoringEngine(profile)
    payload = _make_payload(
        close_price=51000.0,
        ema_200=50000.0,
        adx_14=30.0,
        rsi_14=44.0,
        orderbook_imbalance=1.5,
    )

    decision = engine.evaluate(payload)

    assert decision.market_type == MarketType.CEX_PERPETUAL_FUTURES
    assert decision.symbol == "BTC/USDT:USDT"
    assert decision.regime == StrategyRegime.TREND_PULLBACK
    assert decision.total_score == pytest.approx(100.0)
    assert decision.activation_threshold == pytest.approx(75.0)
    assert decision.action == SignalAction.BUY
    assert decision.rejection_reason is None
    assert len(decision.breakdown) == 4
    assert all(item.passed and item.points_awarded == item.max_points for item in decision.breakdown)


def test_default_trend_pullback_exact_threshold_75_buy() -> None:
    profile = build_default_trend_pullback_profile()
    engine = WeightedScoringEngine(profile)
    # 30.0 (ema200) + 20.0 (adx) + 25.0 (rsi) = 75.0; orderbook_imbalance=1.0 (< 1.3) -> 0.0
    payload = _make_payload(
        close_price=51000.0,
        ema_200=50000.0,
        adx_14=25.0,
        rsi_14=40.0,
        orderbook_imbalance=1.0,
    )

    decision = engine.evaluate(payload)

    assert decision.total_score == pytest.approx(75.0)
    assert decision.action == SignalAction.BUY
    assert decision.rejection_reason is None


def test_default_trend_pullback_below_threshold_hold_with_reason() -> None:
    profile = build_default_trend_pullback_profile()
    engine = WeightedScoringEngine(profile)
    # Only ema200 (30.0) and rsi_14 (25.0) pass -> total_score = 55.0 < 75.0
    payload = _make_payload(
        close_price=51000.0,
        ema_200=50000.0,
        adx_14=18.0,
        rsi_14=45.0,
        orderbook_imbalance=0.9,
    )

    decision = engine.evaluate(payload)

    assert decision.total_score == pytest.approx(55.0)
    assert decision.action == SignalAction.HOLD
    assert decision.rejection_reason is not None
    assert "55.0000" in decision.rejection_reason
    assert "75.0000" in decision.rejection_reason


def test_short_profile_generates_sell_when_score_meets_threshold() -> None:
    short_profile = StrategyProfile(
        profile_id="short_momentum_breakdown_v2",
        name="Short Momentum Breakdown",
        regime=StrategyRegime.MOMENTUM_BREAKOUT,
        direction="SHORT",
        activation_threshold=70.0,
        rules=(
            ScoringRule(
                rule_id="mb_short_below_ema200",
                description="Price below EMA200",
                regime=StrategyRegime.MOMENTUM_BREAKOUT,
                direction="SHORT",
                metric="price_vs_ema200_pct",
                operator=RuleOperator.LT,
                threshold_min=0.0,
                threshold_max=None,
                weight=40.0,
            ),
            ScoringRule(
                rule_id="mb_short_strong_adx",
                description="ADX >= 25",
                regime=StrategyRegime.MOMENTUM_BREAKOUT,
                direction="SHORT",
                metric="adx_14",
                operator=RuleOperator.GTE,
                threshold_min=25.0,
                threshold_max=None,
                weight=35.0,
            ),
            ScoringRule(
                rule_id="mb_short_ask_pressure",
                description="Orderbook imbalance <= 0.75",
                regime=StrategyRegime.MOMENTUM_BREAKOUT,
                direction="SHORT",
                metric="orderbook_imbalance",
                operator=RuleOperator.LTE,
                threshold_min=0.75,
                threshold_max=None,
                weight=25.0,
            ),
        ),
    )
    engine = WeightedScoringEngine(short_profile)
    payload = _make_payload(
        close_price=49000.0,
        ema_200=50000.0,
        adx_14=32.0,
        orderbook_imbalance=0.7,
    )

    decision = engine.evaluate(payload)

    assert decision.total_score == pytest.approx(100.0)
    assert decision.action == SignalAction.SELL
    assert decision.rejection_reason is None


def test_none_metrics_handled_gracefully_without_error() -> None:
    profile = build_default_trend_pullback_profile()
    engine = WeightedScoringEngine(profile)
    # ema_200=None (candle_count < 200) and orderbook_imbalance=None
    # adx_14=28.0 (20.0 pts) and rsi_14=42.0 (25.0 pts) still pass -> 45.0 pts
    payload = _make_payload(
        candle_count=120,
        close_price=51000.0,
        ema_200=None,
        adx_14=28.0,
        rsi_14=42.0,
        orderbook_imbalance=None,
        available_ask_liquidity_usdt=0.0,
        available_bid_liquidity_usdt=0.0,
    )

    decision = engine.evaluate(payload)

    assert decision.action == SignalAction.HOLD
    assert decision.total_score == pytest.approx(45.0)
    assert decision.rejection_reason is not None

    by_id = {item.rule_id: item for item in decision.breakdown}
    assert by_id["tp_long_macro_ema200"].passed is False
    assert by_id["tp_long_macro_ema200"].observed_value is None
    assert by_id["tp_long_macro_ema200"].points_awarded == pytest.approx(0.0)
    assert "None" in by_id["tp_long_macro_ema200"].reason

    assert by_id["tp_long_orderbook_imbalance"].passed is False
    assert by_id["tp_long_orderbook_imbalance"].observed_value is None
    assert by_id["tp_long_orderbook_imbalance"].points_awarded == pytest.approx(0.0)
    assert "None" in by_id["tp_long_orderbook_imbalance"].reason

    assert by_id["tp_long_adx_strength"].passed is True
    assert by_id["tp_long_adx_strength"].points_awarded == pytest.approx(20.0)
    assert by_id["tp_long_rsi_pullback"].passed is True
    assert by_id["tp_long_rsi_pullback"].points_awarded == pytest.approx(25.0)


def test_profile_validation_errors() -> None:
    # 1. Total weight > 100.0
    with pytest.raises(ValueError):
        StrategyProfile(
            profile_id="overweight_profile",
            name="Overweight Profile",
            regime=StrategyRegime.TREND_PULLBACK,
            direction="LONG",
            activation_threshold=75.0,
            rules=(
                ScoringRule(
                    rule_id="r1",
                    description="Rule 1",
                    regime=StrategyRegime.TREND_PULLBACK,
                    direction="LONG",
                    metric="adx_14",
                    operator=RuleOperator.GTE,
                    threshold_min=20.0,
                    threshold_max=None,
                    weight=60.0,
                ),
                ScoringRule(
                    rule_id="r2",
                    description="Rule 2",
                    regime=StrategyRegime.TREND_PULLBACK,
                    direction="LONG",
                    metric="orderbook_imbalance",
                    operator=RuleOperator.GTE,
                    threshold_min=1.2,
                    threshold_max=None,
                    weight=40.0001,
                ),
            ),
        )

    # 2. Rule regime mismatch with profile regime
    with pytest.raises(ValueError):
        StrategyProfile(
            profile_id="regime_mismatch_profile",
            name="Regime Mismatch",
            regime=StrategyRegime.TREND_PULLBACK,
            direction="LONG",
            activation_threshold=75.0,
            rules=(
                ScoringRule(
                    rule_id="r_wrong_regime",
                    description="Wrong regime",
                    regime=StrategyRegime.MOMENTUM_BREAKOUT,
                    direction="LONG",
                    metric="adx_14",
                    operator=RuleOperator.GTE,
                    threshold_min=25.0,
                    threshold_max=None,
                    weight=50.0,
                ),
            ),
        )

    # 3. Rule direction mismatch with profile direction
    with pytest.raises(ValueError):
        StrategyProfile(
            profile_id="direction_mismatch_profile",
            name="Direction Mismatch",
            regime=StrategyRegime.TREND_PULLBACK,
            direction="LONG",
            activation_threshold=75.0,
            rules=(
                ScoringRule(
                    rule_id="r_wrong_dir",
                    description="Wrong direction",
                    regime=StrategyRegime.TREND_PULLBACK,
                    direction="SHORT",
                    metric="adx_14",
                    operator=RuleOperator.GTE,
                    threshold_min=25.0,
                    threshold_max=None,
                    weight=50.0,
                ),
            ),
        )

    # 4. Contradictory: MOMENTUM_BREAKOUT LONG with rsi_14 <= 30.0
    with pytest.raises(ValueError):
        StrategyProfile(
            profile_id="contradictory_breakout_oversold",
            name="Contradictory Breakout Oversold",
            regime=StrategyRegime.MOMENTUM_BREAKOUT,
            direction="LONG",
            activation_threshold=75.0,
            rules=(
                ScoringRule(
                    rule_id="mb_long_rsi_lte_30",
                    description="Oversold RSI inside momentum breakout long",
                    regime=StrategyRegime.MOMENTUM_BREAKOUT,
                    direction="LONG",
                    metric="rsi_14",
                    operator=RuleOperator.LTE,
                    threshold_min=30.0,
                    threshold_max=None,
                    weight=50.0,
                ),
            ),
        )

    # 5. Contradictory: MEAN_REVERSION LONG with rsi_14 > 70.0
    with pytest.raises(ValueError):
        StrategyProfile(
            profile_id="contradictory_mean_reversion_overbought",
            name="Contradictory Mean Reversion Overbought",
            regime=StrategyRegime.MEAN_REVERSION,
            direction="LONG",
            activation_threshold=75.0,
            rules=(
                ScoringRule(
                    rule_id="mr_long_rsi_gt_70",
                    description="Overbought RSI inside mean reversion long",
                    regime=StrategyRegime.MEAN_REVERSION,
                    direction="LONG",
                    metric="rsi_14",
                    operator=RuleOperator.GT,
                    threshold_min=70.0,
                    threshold_max=None,
                    weight=50.0,
                ),
            ),
        )
