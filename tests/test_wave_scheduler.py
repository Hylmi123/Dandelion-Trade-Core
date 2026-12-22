from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.multi_account_allocator import (
    AccountAllocationProfile,
    AllocatorConfig,
    BatchExecutionStatus,
    MultiAccountLiquidityAllocator,
    RiskAdjustmentContext,
    ScheduledBatchOrder,
)
from src.fees import build_default_fee_registry
from src.models.schemas import (
    MarketType,
    OrderbookLevel,
    OrderbookSnapshot,
    SignalAction,
    SignalDecision,
    StrategyRegime,
)

_TS = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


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
        min_notional_usdt=Decimal(10),
    )


def _ob(bid_qty: float, ask_qty: float) -> ValidatedOrderbook:
    return ValidatedOrderbook(
        snapshot=OrderbookSnapshot(
            symbol="BTC/USDT:USDT",
            timestamp=_TS,
            bids=(OrderbookLevel(price=49995.0, quantity=bid_qty),),
            asks=(OrderbookLevel(price=50005.0, quantity=ask_qty),),
        ),
        best_bid=Decimal(49995),
        best_ask=Decimal(50005),
        mid_price=Decimal(50000),
        spread_pct=Decimal("0.0002"),
        age_ms=50,
    )


def _decision(action: SignalAction = SignalAction.BUY) -> SignalDecision:
    return SignalDecision(
        decision_id=uuid4(),
        market_type=MarketType.CEX_PERPETUAL_FUTURES,
        symbol="BTC/USDT:USDT",
        timestamp=_TS,
        regime=StrategyRegime.TREND_PULLBACK,
        action=action,
        total_score=85.0,
        activation_threshold=75.0,
        breakdown=(),
    )


def test_plan_wave_guards_hold_risk_block_and_invalid_bounds() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")
    allocator = MultiAccountLiquidityAllocator()
    acc = [AccountAllocationProfile(account_id="acc_1", equity_usdt=Decimal(10000))]

    hold_plan = allocator.plan_wave(
        decision=_decision(SignalAction.HOLD),
        accounts=acc,
        metadata=_meta(),
        validated_ob=_ob(10.0, 10.0),
        fee_profile=binance,
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
        now_utc=_TS,
    )
    assert hold_plan.approved is False

    blocked = allocator.plan_wave(
        decision=_decision(SignalAction.BUY),
        accounts=acc,
        metadata=_meta(),
        validated_ob=_ob(10.0, 10.0),
        fee_profile=binance,
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
        risk_context=RiskAdjustmentContext(allow_new_entries=False, regime_label="STRESS"),
        now_utc=_TS,
    )
    assert blocked.approved is False

    with pytest.raises(ValueError, match="< entry"):
        allocator.plan_wave(
            decision=_decision(SignalAction.BUY),
            accounts=acc,
            metadata=_meta(),
            validated_ob=_ob(10.0, 10.0),
            fee_profile=binance,
            stop_loss_price=Decimal(51000),
            expected_move_pct=Decimal("0.02"),
            now_utc=_TS,
        )


async def test_execute_wave_handles_liquidity_fade_and_min_notional_abort() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")

    async def no_sleep(_seconds: float) -> None:
        return None

    allocator = MultiAccountLiquidityAllocator(
        AllocatorConfig(max_batch_notional_usdt=Decimal(1500), min_notional_usdt=Decimal(50)),
        sleep=no_sleep,
    )
    plan = allocator.plan_wave(
        decision=_decision(SignalAction.BUY),
        accounts=[
            AccountAllocationProfile(
                account_id="acc_1",
                equity_usdt=Decimal(20000),
                max_risk_per_trade_pct=Decimal("0.01"),
                max_leverage=Decimal(5),
            )
        ],
        metadata=_meta(),
        validated_ob=_ob(10.0, 10.0),  # 5% cap = 25,000 USDT
        fee_profile=binance,
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
        now_utc=_TS,
    )
    assert len(plan.scheduled_batches) >= 3

    # Batch 2 sees tiny remaining cap (20 USDT < 50 min_notional) -> ABORTED_MIN_NOTIONAL
    # Batch 3 sees complete liquidity fade (fresh cap < already dispatched) -> ABORTED_LIQUIDITY_FADE
    first_notional = plan.scheduled_batches[0].estimated_notional_usdt
    tiny_liq_qty = float((first_notional + Decimal(20)) / Decimal(49995) / Decimal("0.05"))
    faded_liq_qty = float((first_notional - Decimal(100)) / Decimal(49995) / Decimal("0.05"))

    requotes = [_ob(tiny_liq_qty, tiny_liq_qty), _ob(faded_liq_qty, faded_liq_qty)]
    dispatched: list[ScheduledBatchOrder] = []

    async def fake_requote() -> ValidatedOrderbook:
        return requotes.pop(0)

    async def fake_dispatch(order: ScheduledBatchOrder) -> None:
        dispatched.append(order)

    report = await allocator.execute_wave_with_requote(
        plan,
        metadata=_meta(),
        requote_fn=fake_requote,
        dispatch_fn=fake_dispatch,
    )
    assert report.batches_dispatched == 1
    assert report.results[1].status == BatchExecutionStatus.ABORTED_MIN_NOTIONAL
    assert report.results[2].status == BatchExecutionStatus.ABORTED_LIQUIDITY_FADE
    assert report.aborted_wave_early is True

    # Unapproved plan short-circuits cleanly
    empty_report = await allocator.execute_wave_with_requote(
        plan.model_copy(update={"approved": False}),
        metadata=_meta(),
        requote_fn=fake_requote,
        dispatch_fn=fake_dispatch,
    )
    assert empty_report.batches_dispatched == 0