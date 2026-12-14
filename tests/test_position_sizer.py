from __future__ import annotations

import math
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.models.schemas import (
    IndicatorPayload,
    MarketType,
    OrderSide,
    PositionSizingResult,
    SignalAction,
    SignalDecision,
    StrategyRegime,
)
from src.risk import LiquidityAwarePositionSizer, RiskConfig


def _make_decision(
    *,
    symbol: str = "BTC/USDT:USDT",
    action: SignalAction = SignalAction.BUY,
    regime: StrategyRegime = StrategyRegime.TREND_PULLBACK,
    total_score: float = 85.0,
    activation_threshold: float = 75.0,
    rejection_reason: str | None = None,
) -> SignalDecision:
    return SignalDecision(
        decision_id=uuid4(),
        market_type=MarketType.CEX_PERPETUAL_FUTURES,
        symbol=symbol,
        timestamp=datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc),
        regime=regime,
        action=action,
        total_score=total_score,
        activation_threshold=activation_threshold,
        breakdown=(),
        rejection_reason=rejection_reason,
    )


def _make_payload(
    *,
    symbol: str = "BTC/USDT:USDT",
    close_price: float = 50000.0,
    atr_14: float | None = 500.0,
    available_ask_liquidity_usdt: float = 500000.0,
    available_bid_liquidity_usdt: float = 500000.0,
    candle_count: int = 250,
) -> IndicatorPayload:
    return IndicatorPayload(
        symbol=symbol,
        timestamp=datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc),
        candle_count=candle_count,
        close_price=close_price,
        ema_50=49800.0,
        ema_200=49000.0,
        rsi_14=45.0,
        adx_14=28.0,
        atr_14=atr_14,
        orderbook_imbalance=1.4,
        available_ask_liquidity_usdt=available_ask_liquidity_usdt,
        available_bid_liquidity_usdt=available_bid_liquidity_usdt,
    )


def test_long_normal_abundant_liquidity_exact_math() -> None:
    config = RiskConfig(
        account_equity_usdt=10000.0,
        max_risk_per_trade_pct=0.01,  # 100.0 USDT risk
        atr_sl_multiplier=2.0,        # sl_distance = 500 * 2.0 = 1000.0 -> stop_loss_pct = 1000 / 50000 = 0.02
        atr_tp_multiplier=3.0,        # tp_distance = 500 * 3.0 = 1500.0 -> take_profit = 51500.0
        max_orderbook_depth_pct=0.05,
        min_notional_usdt=10.0,
    )
    sizer = LiquidityAwarePositionSizer(config)
    decision = _make_decision(action=SignalAction.BUY)
    # Ask liquidity = 500,000 -> 5% cap = 25,000 USDT; requested = 100 / 0.02 = 5,000 USDT
    payload = _make_payload(
        close_price=50000.0,
        atr_14=500.0,
        available_ask_liquidity_usdt=500000.0,
        available_bid_liquidity_usdt=10000.0,
    )
    step = 0.001

    result = sizer.calculate_position_size(decision, payload, quantity_step=step)

    expected_sl = 50000.0 - (500.0 * 2.0)
    expected_tp = 50000.0 + (500.0 * 3.0)
    expected_risk_usdt = 10000.0 * 0.01
    expected_sl_pct = (500.0 * 2.0) / 50000.0
    expected_requested_notional = expected_risk_usdt / expected_sl_pct
    expected_liq_cap = 500000.0 * 0.05
    expected_qty = math.floor((expected_requested_notional / 50000.0) / step) * step
    expected_approved_notional = expected_qty * 50000.0

    assert isinstance(result, PositionSizingResult)
    assert result.approved is True
    assert result.side == OrderSide.LONG
    assert result.stop_loss_price < result.entry_price < result.take_profit_price
    assert result.stop_loss_price == pytest.approx(expected_sl)
    assert result.take_profit_price == pytest.approx(expected_tp)
    assert result.requested_notional_usdt == pytest.approx(expected_requested_notional)
    assert result.liquidity_cap_usdt == pytest.approx(expected_liq_cap)
    assert result.capped_by_liquidity is False
    assert result.approved_quantity == pytest.approx(expected_qty)
    assert result.approved_notional_usdt == pytest.approx(expected_approved_notional)
    assert result.rejection_reason is None


def test_short_normal_uses_bid_liquidity_and_inverted_sl_tp() -> None:
    config = RiskConfig(
        account_equity_usdt=10000.0,
        max_risk_per_trade_pct=0.01,
        atr_sl_multiplier=2.0,
        atr_tp_multiplier=3.0,
        max_orderbook_depth_pct=0.05,
        min_notional_usdt=10.0,
    )
    sizer = LiquidityAwarePositionSizer(config)
    decision = _make_decision(action=SignalAction.SELL)
    # Requested notional = 5,000.0 USDT.
    # Set bid liquidity low (e.g., 40,000 -> 5% cap = 2,000.0 USDT) while ask liquidity is huge (1,000,000).
    # SHORT must use available_bid_liquidity_usdt (40,000), capping notional at 2,000.0 USDT.
    payload = _make_payload(
        close_price=40000.0,
        atr_14=400.0,
        available_bid_liquidity_usdt=40000.0,
        available_ask_liquidity_usdt=1000000.0,
    )
    step = 0.001

    result = sizer.calculate_position_size(decision, payload, quantity_step=step)

    expected_sl = 40000.0 + (400.0 * 2.0)  # 40800.0
    expected_tp = 40000.0 - (400.0 * 3.0)  # 38800.0
    expected_liq_cap = 40000.0 * 0.05    # 2000.0
    expected_qty = math.floor((expected_liq_cap / 40000.0) / step) * step
    expected_approved_notional = expected_qty * 40000.0

    assert result.approved is True
    assert result.side == OrderSide.SHORT
    assert result.take_profit_price < result.entry_price < result.stop_loss_price
    assert result.stop_loss_price == pytest.approx(expected_sl)
    assert result.take_profit_price == pytest.approx(expected_tp)
    assert result.liquidity_cap_usdt == pytest.approx(expected_liq_cap)
    assert result.capped_by_liquidity is True
    assert result.approved_quantity == pytest.approx(expected_qty)
    assert result.approved_notional_usdt == pytest.approx(expected_approved_notional)
    assert result.approved_notional_usdt <= result.liquidity_cap_usdt + 1e-9
    assert result.rejection_reason is None


def test_long_capped_by_liquidity_5_percent() -> None:
    config = RiskConfig(
        account_equity_usdt=25000.0,
        max_risk_per_trade_pct=0.02,  # 500.0 USDT risk
        atr_sl_multiplier=2.0,        # sl_distance = 500 -> sl_pct = 0.01 -> requested = 50,000.0 USDT
        atr_tp_multiplier=3.0,
        max_orderbook_depth_pct=0.05,
        min_notional_usdt=10.0,
    )
    sizer = LiquidityAwarePositionSizer(config)
    decision = _make_decision(action=SignalAction.BUY)
    # Ask liquidity = 120,000 -> 5% liquidity_cap_usdt = 6,000.0 USDT (< requested 50,000.0 USDT)
    payload = _make_payload(
        close_price=50000.0,
        atr_14=250.0,
        available_ask_liquidity_usdt=120000.0,
        available_bid_liquidity_usdt=500000.0,
    )
    step = 0.001

    result = sizer.calculate_position_size(decision, payload, quantity_step=step)

    expected_cap = 120000.0 * 0.05  # 6000.0
    expected_qty = math.floor((expected_cap / 50000.0) / step) * step  # floor(0.12 / 0.001) * 0.001 = 0.12

    assert result.approved is True
    assert result.side == OrderSide.LONG
    assert result.requested_notional_usdt == pytest.approx(50000.0)
    assert result.liquidity_cap_usdt == pytest.approx(expected_cap)
    assert result.capped_by_liquidity is True
    assert result.approved_quantity == pytest.approx(expected_qty)
    assert result.approved_notional_usdt == pytest.approx(expected_qty * 50000.0)
    assert result.approved_notional_usdt <= result.liquidity_cap_usdt + 1e-9


def test_rejections_without_crash() -> None:
    config = RiskConfig(
        account_equity_usdt=10000.0,
        max_risk_per_trade_pct=0.01,
        atr_sl_multiplier=2.0,
        atr_tp_multiplier=3.0,
        max_orderbook_depth_pct=0.05,
        min_notional_usdt=10.0,
    )
    sizer = LiquidityAwarePositionSizer(config)

    # 1. HOLD action
    hold_decision = _make_decision(
        action=SignalAction.HOLD,
        total_score=50.0,
        rejection_reason="Score below threshold.",
    )
    hold_result = sizer.calculate_position_size(hold_decision, _make_payload())
    assert hold_result.approved is False
    assert hold_result.approved_notional_usdt == 0.0
    assert hold_result.approved_quantity == 0.0
    assert hold_result.rejection_reason is not None and len(hold_result.rejection_reason) > 0

    # 2. atr_14 is None
    buy_decision = _make_decision(action=SignalAction.BUY)
    none_atr_payload = _make_payload(atr_14=None)
    atr_result = sizer.calculate_position_size(buy_decision, none_atr_payload)
    assert atr_result.approved is False
    assert atr_result.approved_notional_usdt == 0.0
    assert atr_result.approved_quantity == 0.0
    assert atr_result.rejection_reason is not None and len(atr_result.rejection_reason) > 0

    # 3. Zero orderbook liquidity -> liquidity_cap_usdt = 0.0 -> below min_notional_usdt (10.0)
    zero_liq_payload = _make_payload(available_ask_liquidity_usdt=0.0)
    zero_liq_result = sizer.calculate_position_size(buy_decision, zero_liq_payload)
    assert zero_liq_result.approved is False
    assert zero_liq_result.liquidity_cap_usdt == 0.0
    assert zero_liq_result.capped_by_liquidity is True
    assert zero_liq_result.approved_notional_usdt == 0.0
    assert zero_liq_result.approved_quantity == 0.0
    assert zero_liq_result.rejection_reason is not None and len(zero_liq_result.rejection_reason) > 0

    # 4. Capped notional below min_notional_usdt (e.g., ask liquidity = 100 -> 5% cap = 5.0 USDT < 10.0 USDT)
    below_min_payload = _make_payload(available_ask_liquidity_usdt=100.0)
    below_min_result = sizer.calculate_position_size(buy_decision, below_min_payload)
    assert below_min_result.approved is False
    assert below_min_result.liquidity_cap_usdt == pytest.approx(5.0)
    assert below_min_result.capped_by_liquidity is True
    assert below_min_result.approved_notional_usdt == 0.0
    assert below_min_result.approved_quantity == 0.0
    assert below_min_result.rejection_reason is not None and len(below_min_result.rejection_reason) > 0


def test_validation_errors() -> None:
    # 1. max_orderbook_depth_pct > 0.05 in RiskConfig
    with pytest.raises(ValueError):
        RiskConfig(
            account_equity_usdt=10000.0,
            max_orderbook_depth_pct=0.0501,
        )

    config = RiskConfig(account_equity_usdt=10000.0)
    sizer = LiquidityAwarePositionSizer(config)

    # 2. Symbol mismatch between decision and payload
    mismatched_decision = _make_decision(symbol="ETH/USDT:USDT", action=SignalAction.BUY)
    btc_payload = _make_payload(symbol="BTC/USDT:USDT")
    with pytest.raises(ValueError):
        sizer.calculate_position_size(mismatched_decision, btc_payload)

    # 3. quantity_step <= 0
    valid_decision = _make_decision(symbol="BTC/USDT:USDT", action=SignalAction.BUY)
    with pytest.raises(ValueError):
        sizer.calculate_position_size(valid_decision, btc_payload, quantity_step=0.0)

    with pytest.raises(ValueError):
        sizer.calculate_position_size(valid_decision, btc_payload, quantity_step=-0.01)
