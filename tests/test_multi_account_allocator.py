from __future__ import annotations

import random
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
    StrategySleeve,
    build_deterministic_client_order_id,
)
from src.fees import ExecutionRole, build_default_fee_registry
from src.models.schemas import (
    MarketType,
    OrderbookLevel,
    OrderbookSnapshot,
    SignalAction,
    SignalDecision,
    StrategyRegime,
)

_TS = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)


def _metadata() -> InstrumentMetadata:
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
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.0005"),
        max_leverage=Decimal(50),
    )


def _orderbook(*, mid: float = 50000.0, bid_qty: float = 5.0, ask_qty: float = 5.0) -> ValidatedOrderbook:
    best_bid = mid - 5.0
    best_ask = mid + 5.0
    bid_d = Decimal(str(best_bid))
    ask_d = Decimal(str(best_ask))
    mid_d = (bid_d + ask_d) / Decimal(2)
    spread_pct = (ask_d - bid_d) / mid_d
    return ValidatedOrderbook(
        snapshot=OrderbookSnapshot(
            symbol="BTC/USDT:USDT",
            timestamp=_TS,
            bids=(OrderbookLevel(price=best_bid, quantity=bid_qty),),
            asks=(OrderbookLevel(price=best_ask, quantity=ask_qty),),
        ),
        best_bid=bid_d,
        best_ask=ask_d,
        mid_price=mid_d,
        spread_pct=spread_pct,
        age_ms=100,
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


def test_proportional_tier_allocation_respects_5pct_cap_and_exit_side_liquidity() -> None:
    registry = build_default_fee_registry()
    binance = registry.get_profile("binanceusdm")
    meta = _metadata()
    # Entry (ask) is deep (10 BTC = ~500k USDT), but exit (bid) is thin (2 BTC = ~100k USDT).
    # Conservative cap = 5% of ~100k = ~4,999.50 USDT.
    ob = _orderbook(mid=50000.0, bid_qty=2.0, ask_qty=10.0)

    accounts = [
        AccountAllocationProfile(
            account_id="acc_alpha",
            equity_usdt=Decimal(50000),
            tier_weight=Decimal(2),
            max_risk_per_trade_pct=Decimal("0.01"),
            max_leverage=Decimal(5),
        ),
        AccountAllocationProfile(
            account_id="acc_beta",
            equity_usdt=Decimal(50000),
            tier_weight=Decimal(1),
            max_risk_per_trade_pct=Decimal("0.01"),
            max_leverage=Decimal(5),
        ),
    ]
    allocator = MultiAccountLiquidityAllocator(
        AllocatorConfig(max_batch_notional_usdt=Decimal(2000)),
        rng=random.Random(7),
    )
    plan = allocator.plan_wave(
        decision=_decision(SignalAction.BUY),
        accounts=accounts,
        metadata=meta,
        validated_ob=ob,
        fee_profile=binance,
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
        now_utc=_TS,
    )

    assert plan.approved is True
    assert plan.aggregate_liquidity_cap_usdt == Decimal("4999.5")
    assert plan.total_approved_notional_usdt <= plan.aggregate_liquidity_cap_usdt

    by_id = {d.account_id: d for d in plan.account_decisions}
    assert by_id["acc_alpha"].approved is True
    assert by_id["acc_beta"].approved is True
    assert by_id["acc_alpha"].capped_by_liquidity is True
    assert by_id["acc_alpha"].approved_notional_usdt > by_id["acc_beta"].approved_notional_usdt

    # All clientOrderIds unique and <= 28 chars
    oids = [b.client_order_id for b in plan.scheduled_batches]
    assert len(oids) == len(set(oids))
    assert all(len(oid) <= 28 for oid in oids)


def test_leverage_heat_correlation_and_tri_layer_throttle() -> None:
    registry = build_default_fee_registry()
    binance = registry.get_profile("binanceusdm")
    meta = _metadata()
    ob = _orderbook(mid=50000.0, bid_qty=50.0, ask_qty=50.0)

    # Very tight SL (0.1% away) would imply huge risk-based notional; max_leverage=3 caps it!
    accounts = [
        AccountAllocationProfile(
            account_id="acc_tight",
            equity_usdt=Decimal(10000),
            max_risk_per_trade_pct=Decimal("0.02"),
            max_leverage=Decimal(3),
        ),
        AccountAllocationProfile(
            account_id="acc_hot",
            equity_usdt=Decimal(10000),
            current_open_risk_pct=Decimal("0.05"),
            max_portfolio_heat_pct=Decimal("0.05"),
        ),
        AccountAllocationProfile(
            account_id="acc_corr",
            equity_usdt=Decimal(10000),
            correlated_exposure_count=3,
            max_correlated_positions=3,
        ),
        AccountAllocationProfile(
            account_id="acc_scalp_caution",
            equity_usdt=Decimal(10000),
            sleeve=StrategySleeve.SCALP,
        ),
    ]
    caution_ts = datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)  # 1h after 08:00 funding
    allocator = MultiAccountLiquidityAllocator(
        AllocatorConfig(min_move_to_cost_ratio=Decimal("2.0")),
        rng=random.Random(1),
    )
    plan = allocator.plan_wave(
        decision=_decision(SignalAction.BUY),
        accounts=accounts,
        metadata=meta,
        validated_ob=ob,
        fee_profile=binance,
        stop_loss_price=Decimal(49950),
        take_profit_price=Decimal(50500),
        risk_context=RiskAdjustmentContext(
            risk_multiplier=Decimal("0.5"),
            regime_label="ELEVATED",
            skip_scalp_in_post_funding_caution=True,
        ),
        now_utc=caution_ts,
    )

    by_id = {d.account_id: d for d in plan.account_decisions}
    assert by_id["acc_tight"].approved is True
    assert by_id["acc_tight"].capped_by_leverage is True
    assert by_id["acc_tight"].effective_leverage <= Decimal(3)
    assert by_id["acc_hot"].approved is False
    assert by_id["acc_hot"].capped_by_portfolio_heat is True
    assert by_id["acc_corr"].approved is False
    assert by_id["acc_scalp_caution"].approved is False
    assert "post-funding" in (by_id["acc_scalp_caution"].rejection_reason or "").lower()


def test_fee_cost_gate_rejects_high_cost_taker_wave() -> None:
    registry = build_default_fee_registry()
    bitget = registry.get_profile("bitget")  # 12 bps round-trip taker
    allocator = MultiAccountLiquidityAllocator(
        AllocatorConfig(
            entry_role=ExecutionRole.TAKER,
            exit_role=ExecutionRole.TAKER,
            min_move_to_cost_ratio=Decimal("4.0"),
        )
    )
    plan = allocator.plan_wave(
        decision=_decision(SignalAction.BUY),
        accounts=[AccountAllocationProfile(account_id="acc_1", equity_usdt=Decimal(10000))],
        metadata=_metadata(),
        validated_ob=_orderbook(mid=50000.0, bid_qty=20.0, ask_qty=20.0),
        fee_profile=bitget,
        stop_loss_price=Decimal(49850),
        take_profit_price=Decimal(50150),  # 30 bps move vs 14 bps cost -> ratio < 4.0
        now_utc=_TS,
    )
    assert plan.approved is False
    assert plan.cost_gate is not None and plan.cost_gate.approved is False


async def test_mid_wave_requote_jitter_bounds_shrink_and_spread_abort() -> None:
    registry = build_default_fee_registry()
    binance = registry.get_profile("binanceusdm")
    meta = _metadata()
    initial_ob = _orderbook(mid=50000.0, bid_qty=10.0, ask_qty=10.0)  # cap ~ 25,000 USDT

    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    allocator = MultiAccountLiquidityAllocator(
        AllocatorConfig(max_batch_notional_usdt=Decimal(3000)),
        rng=random.Random(123),
        sleep=fake_sleep,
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
        metadata=meta,
        validated_ob=initial_ob,
        fee_profile=binance,
        stop_loss_price=Decimal(49000),
        take_profit_price=Decimal(51500),
        now_utc=_TS,
    )
    assert len(plan.scheduled_batches) >= 3

    # Batch 1 dispatches normally; batch 2 sees faded liquidity (cap=4500, already spent ~3000 -> shrinks);
    # batch 3 sees spread spike (1.0% > 0.5%) -> aborts remaining wave!
    requote_seq = [
        _orderbook(mid=50000.0, bid_qty=1.8, ask_qty=1.8),  # cap ~ 4499.55 USDT -> shrinks batch 2
        ValidatedOrderbook(
            snapshot=OrderbookSnapshot(
                symbol="BTC/USDT:USDT",
                timestamp=_TS,
                bids=(OrderbookLevel(price=49750.0, quantity=10.0),),
                asks=(OrderbookLevel(price=50250.0, quantity=10.0),),
            ),
            best_bid=Decimal(49750),
            best_ask=Decimal(50250),
            mid_price=Decimal(50000),
            spread_pct=Decimal("0.01"),
            age_ms=50,
        ),
    ]
    dispatched: list[ScheduledBatchOrder] = []

    async def fake_requote() -> ValidatedOrderbook:
        return requote_seq.pop(0)

    async def fake_dispatch(order: ScheduledBatchOrder) -> None:
        dispatched.append(order)

    report = await allocator.execute_wave_with_requote(
        plan,
        metadata=meta,
        requote_fn=fake_requote,
        dispatch_fn=fake_dispatch,
    )

    # Jitter strictly within 50-300ms for all delayed batches
    assert len(sleep_calls) >= 2
    assert all(0.050 <= delay <= 0.300 for delay in sleep_calls)
    assert report.batches_dispatched == 2
    assert report.aborted_wave_early is True
    assert report.results[1].status == BatchExecutionStatus.SHRUNK_AND_DISPATCHED
    assert report.results[2].status == BatchExecutionStatus.ABORTED_SPREAD_SPIKE
    assert dispatched[1].quantity < plan.scheduled_batches[1].quantity


def test_config_rejects_depth_cap_above_5_percent_and_client_oid_deterministic() -> None:
    with pytest.raises(ValueError, match="5%"):
        AllocatorConfig(max_orderbook_depth_pct=Decimal("0.051"))

    oid1 = build_deterministic_client_order_id(wave_id="wave-1", account_id="acc_a", batch_index=0)
    oid2 = build_deterministic_client_order_id(wave_id="wave-1", account_id="acc_a", batch_index=0)
    oid3 = build_deterministic_client_order_id(wave_id="wave-1", account_id="acc_a", batch_index=1)
    assert oid1 == oid2
    assert oid1 != oid3
    assert len(oid1) == 28
