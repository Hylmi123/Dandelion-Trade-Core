from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from src.fees import (
    ExecutionRole,
    FeeDataError,
    FeeSyncSource,
    TokenDiscount,
    UnknownVenueError,
    VenueFeeProfile,
    VenueIsolationError,
    build_default_fee_registry,
    evaluate_cost_gate,
)
from src.models.schemas import OrderSide


class FakeTradingFeesClient:
    def __init__(self, payload: Mapping[str, Mapping[str, object]]) -> None:
        self._payload = payload

    async def fetch_trading_fees(self) -> Mapping[str, Mapping[str, object]]:
        return self._payload


def test_default_registry_base_fees_and_api_eligibility_guard() -> None:
    registry = build_default_fee_registry()

    binance = registry.get_profile("binanceusdm")
    assert binance.effective_fee_rate(ExecutionRole.MAKER) == Decimal("0.00020")
    assert binance.effective_fee_rate(ExecutionRole.TAKER) == Decimal("0.00050")
    assert binance.effective_round_trip_fee_rate(
        entry_role=ExecutionRole.TAKER,
        exit_role=ExecutionRole.TAKER,
    ) == Decimal("0.00100")

    # Enabling BNB discount applies to API orders on Binance
    binance_bnb = binance.model_copy(
        update={
            "token_discount": TokenDiscount(
                token_symbol="BNB",
                discount_rate=Decimal("0.10"),
                enabled=True,
                api_eligible=True,
            )
        }
    )
    assert binance_bnb.effective_fee_rate(ExecutionRole.TAKER, is_api_order=True) == Decimal(
        "0.000450"
    )

    # Enabling MNT discount on Bybit MUST be ignored for API bot orders
    bybit = registry.get_profile("bybit")
    assert bybit.token_discount is not None
    bybit_mnt = bybit.model_copy(
        update={
            "token_discount": bybit.token_discount.model_copy(update={"enabled": True}),
        }
    )
    assert bybit_mnt.effective_fee_rate(ExecutionRole.TAKER, is_api_order=True) == Decimal(
        "0.00055"
    )
    assert bybit_mnt.effective_fee_rate(ExecutionRole.TAKER, is_api_order=False) == Decimal(
        "0.000495"
    )


def test_non_cex_benchmark_venue_isolated_from_execution() -> None:
    registry = build_default_fee_registry()

    with pytest.raises(VenueIsolationError):
        registry.get_profile("hyperliquid")

    hl = registry.get_profile("hyperliquid", require_execution_enabled=False)
    assert hl.is_cex is False
    assert hl.execution_enabled is False
    assert hl.funding_interval_hours == 1

    # Cannot construct a non-CEX venue with execution_enabled=True
    with pytest.raises(ValueError, match="Non-CEX"):
        VenueFeeProfile(
            exchange_id="dex_perp",
            display_name="Invalid DEX",
            is_cex=False,
            execution_enabled=True,
            maker_fee_rate=Decimal("0.0001"),
            taker_fee_rate=Decimal("0.0004"),
        )


def test_maker_rebate_is_not_reduced_by_token_discount() -> None:
    profile = VenueFeeProfile(
        exchange_id="rebate_cex",
        display_name="Rebate CEX",
        maker_fee_rate=Decimal("-0.00005"),
        taker_fee_rate=Decimal("0.00040"),
        token_discount=TokenDiscount(
            token_symbol="FEE",
            discount_rate=Decimal("0.20"),
            enabled=True,
            api_eligible=True,
        ),
    )
    assert profile.effective_fee_rate(ExecutionRole.MAKER) == Decimal("-0.00005")
    assert profile.effective_fee_rate(ExecutionRole.TAKER) == Decimal("0.00032")


def test_funding_schedule_caution_window_and_signed_cost() -> None:
    registry = build_default_fee_registry()
    binance = registry.get_profile("binanceusdm")

    ts_caution = datetime(2026, 12, 21, 9, 15, 0, tzinfo=UTC)
    assert binance.previous_funding_time_utc(ts_caution) == datetime(
        2026, 12, 21, 8, 0, 0, tzinfo=UTC
    )
    assert binance.next_funding_time_utc(ts_caution) == datetime(
        2026, 12, 21, 16, 0, 0, tzinfo=UTC
    )
    assert binance.is_in_post_funding_caution_window(ts_caution) is True

    ts_clear = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    assert binance.is_in_post_funding_caution_window(ts_clear) is False

    # LONG pays positive funding; SHORT receives it
    long_cost = binance.estimate_funding_cost_rate(
        Decimal("0.0005"),
        holding_hours=Decimal(16),
        side=OrderSide.LONG,
    )
    short_cost = binance.estimate_funding_cost_rate(
        Decimal("0.0005"),
        holding_hours=Decimal(16),
        side=OrderSide.SHORT,
    )
    assert long_cost == Decimal("0.0010")
    assert short_cost == Decimal("-0.0010")

    with pytest.raises(FeeDataError, match="UTC"):
        binance.is_in_post_funding_caution_window(datetime(2026, 12, 21, 9, 0, 0))


def test_cost_gate_blocks_taker_scalp_and_approves_maker_first() -> None:
    registry = build_default_fee_registry()
    binance = registry.get_profile("binanceusdm")
    ts = datetime(2026, 12, 21, 11, 0, 0, tzinfo=UTC)

    # Scalp expected move 0.30% (30 bps) with Taker->Taker (10 bps) + 2 bps spread + 2 bps slip = 14 bps
    # ratio = 30 / 14 = 2.14 < 4.0 -> REJECTED
    taker_gate = evaluate_cost_gate(
        binance,
        expected_move_pct=Decimal("0.0030"),
        entry_role=ExecutionRole.TAKER,
        exit_role=ExecutionRole.TAKER,
        spread_pct=Decimal("0.0002"),
        estimated_slippage_pct=Decimal("0.0002"),
        min_move_to_cost_ratio=Decimal("4.0"),
        now_utc=ts,
    )
    assert taker_gate.approved is False
    assert taker_gate.total_effective_cost_pct == Decimal("0.00140")
    assert taker_gate.rejection_reason is not None

    # Same setup with Maker->Maker (4 bps) + 2 bps spread = 6 bps -> ratio = 5.0 >= 4.0 -> APPROVED
    maker_gate = evaluate_cost_gate(
        binance,
        expected_move_pct=Decimal("0.0030"),
        entry_role=ExecutionRole.MAKER,
        exit_role=ExecutionRole.MAKER,
        spread_pct=Decimal("0.0002"),
        estimated_slippage_pct=Decimal(0),
        min_move_to_cost_ratio=Decimal("4.0"),
        now_utc=ts,
    )
    assert maker_gate.approved is True
    assert maker_gate.move_to_cost_ratio == Decimal(5)
    assert maker_gate.net_expected_move_pct == Decimal("0.00240")


def test_cost_gate_does_not_let_funding_rebate_mask_high_fees() -> None:
    registry = build_default_fee_registry()
    bybit = registry.get_profile("bybit")

    # Even if SHORT receives huge funding rebate (-0.0010), fee (0.0011) must still satisfy move/cost ratio
    res = evaluate_cost_gate(
        bybit,
        expected_move_pct=Decimal("0.0020"),
        entry_role=ExecutionRole.TAKER,
        exit_role=ExecutionRole.TAKER,
        holding_hours=Decimal(8),
        funding_rate_per_interval=Decimal("0.0010"),
        side=OrderSide.SHORT,
        min_move_to_cost_ratio=Decimal("4.0"),
    )
    assert res.signed_funding_cost_pct == Decimal("-0.0010")
    assert res.conservative_funding_drag_pct == Decimal(0)
    assert res.total_effective_cost_pct == Decimal("0.00110")
    assert res.approved is False


async def test_sync_live_trading_fees_and_venue_comparison() -> None:
    registry = build_default_fee_registry()
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)

    client = FakeTradingFeesClient(
        {
            "BTC/USDT:USDT": {"maker": 0.00010, "taker": 0.00030},
            "ETH/USDT:USDT": {"maker": None, "taker": 0.00030},  # skipped cleanly
        }
    )
    count = await registry.sync_live_trading_fees("bybit", client, now_utc=now)
    assert count == 1

    bybit_btc = registry.get_profile("bybit", symbol="BTC/USDT:USDT")
    assert bybit_btc.source == FeeSyncSource.LIVE_API
    assert bybit_btc.maker_fee_rate == Decimal("0.0001")
    assert bybit_btc.taker_fee_rate == Decimal("0.0003")
    assert bybit_btc.updated_at == now

    # Execution-only comparison excludes Hyperliquid and ranks Bybit BTC override first
    cex_ranked = registry.compare_execution_venues(
        symbol="BTC/USDT:USDT",
        entry_role=ExecutionRole.TAKER,
        exit_role=ExecutionRole.TAKER,
        only_execution_enabled=True,
    )
    assert all(item.is_cex for item in cex_ranked)
    assert cex_ranked[0].exchange_id == "bybit"
    assert cex_ranked[0].round_trip_fee_bps == Decimal("6.0")

    # Benchmark comparison includes Hyperliquid at lowest base taker fee
    all_ranked = registry.compare_execution_venues(
        symbol="SOL/USDT:USDT",
        entry_role=ExecutionRole.TAKER,
        exit_role=ExecutionRole.TAKER,
        only_execution_enabled=False,
    )
    assert all_ranked[0].exchange_id == "hyperliquid"

    with pytest.raises(UnknownVenueError):
        registry.get_profile("nonexistent_cex")
