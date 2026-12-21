from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.adapters.ccxt_futures import InstrumentMetadata, ValidatedOrderbook
from src.execution.live_executor import (
    CircuitBreaker,
    ExecutionOutcome,
    LiveExecutorConfig,
    LiveOrderExecutor,
    ReconciliationFindingType,
)
from src.execution.multi_account_allocator import ScheduledBatchOrder, StrategySleeve
from src.fees import ExecutionRole, build_default_fee_registry
from src.models.schemas import OrderbookLevel, OrderbookSnapshot, OrderSide


class RequestTimeout(Exception):
    """Simulated ambiguous exchange timeout."""


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance_ms(self, ms: int) -> None:
        self.now += timedelta(milliseconds=ms)


class FakeLiveClient:
    def __init__(
        self,
        *,
        create_responses: list[Mapping[str, object] | Exception] | None = None,
        fetch_responses: list[Mapping[str, object]] | None = None,
        open_orders: Sequence[Mapping[str, object]] | None = None,
        positions: Sequence[Mapping[str, object]] | None = None,
        fail_stop_market: bool = False,
        fail_emergency_close: bool = False,
    ) -> None:
        self._create_responses = list(create_responses or [])
        self._fetch_responses = list(fetch_responses or [])
        self._open_orders = list(open_orders or [])
        self._positions = list(positions or [])
        self._fail_stop_market = fail_stop_market
        self._fail_emergency_close = fail_emergency_close
        self.created_orders: list[dict[str, object]] = []
        self.canceled_ids: list[str] = []

    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        record: dict[str, object] = {
            "symbol": symbol,
            "type": order_type,
            "side": side,
            "amount": amount,
            "price": price,
            "params": dict(params or {}),
        }
        self.created_orders.append(record)

        if order_type == "stop_market" and self._fail_stop_market:
            raise RuntimeError("Exchange rejected stop order")
        if order_type == "market" and self._fail_emergency_close:
            raise RuntimeError("Emergency close rejected")

        if self._create_responses:
            nxt = self._create_responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        return {
            "id": f"ord-{len(self.created_orders)}",
            "symbol": symbol,
            "status": "closed" if order_type == "market" else "open",
            "filled": amount if order_type == "market" else 0.0,
            "average": price,
        }

    async def fetch_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        if self._fetch_responses:
            return self._fetch_responses.pop(0)
        return {"id": order_id, "symbol": symbol, "status": "open", "filled": 0.0}

    async def cancel_order(
        self,
        order_id: str,
        symbol: str,
        params: Mapping[str, object] | None = None,
    ) -> Mapping[str, object]:
        self.canceled_ids.append(order_id)
        return {"id": order_id, "symbol": symbol, "status": "canceled"}

    async def fetch_open_orders(
        self,
        symbol: str | None = None,
    ) -> Sequence[Mapping[str, object]]:
        if symbol is None:
            return self._open_orders
        return [o for o in self._open_orders if o.get("symbol") == symbol]

    async def fetch_positions(
        self,
        symbols: Sequence[str] | None = None,
    ) -> Sequence[Mapping[str, object]]:
        if symbols is None:
            return self._positions
        allowed = set(symbols)
        return [p for p in self._positions if p.get("symbol") in allowed]


def _metadata() -> InstrumentMetadata:
    return InstrumentMetadata(
        symbol="BTC/USDT:USDT",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contract_size=Decimal(1),
        quantity_step=Decimal("0.001"),
        price_tick=Decimal("0.1"),
        min_notional_usdt=Decimal(5),
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.0005"),
    )


def _orderbook(ts: datetime) -> ValidatedOrderbook:
    return ValidatedOrderbook(
        snapshot=OrderbookSnapshot(
            symbol="BTC/USDT:USDT",
            timestamp=ts,
            bids=(OrderbookLevel(price=50000.0, quantity=10.0),),
            asks=(OrderbookLevel(price=50005.0, quantity=10.0),),
        ),
        best_bid=Decimal("50000.0"),
        best_ask=Decimal("50005.0"),
        mid_price=Decimal("50002.5"),
        spread_pct=Decimal("0.0001"),
        age_ms=50,
    )


def _batch(*, client_oid: str = "dtc0123456789abcdef012345678") -> ScheduledBatchOrder:
    return ScheduledBatchOrder(
        wave_id="wave-abc",
        client_order_id=client_oid,
        account_id="acc_1",
        sleeve=StrategySleeve.SWING,
        symbol="BTC/USDT:USDT",
        side=OrderSide.LONG,
        batch_index=0,
        total_account_batches=1,
        sequence_order=0,
        quantity=Decimal("0.1"),
        reference_price=Decimal("50000.0"),
        estimated_notional_usdt=Decimal("5000.0"),
        scheduled_delay_ms=0,
        entry_role=ExecutionRole.MAKER,
    )


async def test_maker_fill_places_mark_price_sl_and_tp_and_emits_telemetry() -> None:
    clock = FakeClock(datetime(2026, 12, 21, 16, 30, 0, tzinfo=UTC))

    async def fake_sleep(seconds: float) -> None:
        clock.advance_ms(int(seconds * 1000))

    binance = build_default_fee_registry().get_profile("binanceusdm")
    client = FakeLiveClient(
        create_responses=[
            {"id": "entry-1", "status": "closed", "filled": 0.1, "average": 50000.0},
            {"id": "sl-1", "status": "open", "filled": 0.0},
            {"id": "tp-1", "status": "open", "filled": 0.0},
        ]
    )
    executor = LiveOrderExecutor(
        LiveExecutorConfig(post_only=True, sl_trigger_price_type="mark_price"),
        clock=clock,
        sleep=fake_sleep,
    )
    tel = await executor.execute_batch(
        client,
        _batch(),
        metadata=_metadata(),
        orderbook=_orderbook(clock.now),
        stop_loss_price=Decimal("49000.0"),
        take_profit_price=Decimal("51500.0"),
        fee_profile=binance,
        mark_price=Decimal("50001.0"),
        funding_rate=Decimal("0.0001"),
    )

    assert tel.outcome == ExecutionOutcome.FILLED
    assert tel.sl_protected is True
    assert tel.sl_order_id == "sl-1"
    assert tel.tp_order_id == "tp-1"
    assert tel.fill_ratio == Decimal(1)
    assert tel.realized_slippage_bps == Decimal(0)
    assert tel.estimated_fee_usdt == Decimal("1.00000")
    assert client.created_orders[0]["params"] == {
        "clientOrderId": "dtc0123456789abcdef012345678",
        "postOnly": True,
    }
    sl_params = client.created_orders[1]["params"]
    assert isinstance(sl_params, dict)
    assert sl_params["reduceOnly"] is True
    assert sl_params["workingType"] == "MARK_PRICE"

    # Duplicate client_order_id is safely ignored
    dup = await executor.execute_batch(
        client,
        _batch(),
        metadata=_metadata(),
        orderbook=_orderbook(clock.now),
        stop_loss_price=Decimal("49000.0"),
    )
    assert dup.outcome == ExecutionOutcome.DUPLICATE_IGNORED


async def test_timeout_cancel_fill_race_protects_partial_fill() -> None:
    clock = FakeClock(datetime(2026, 12, 21, 16, 30, 0, tzinfo=UTC))

    async def fake_sleep(seconds: float) -> None:
        clock.advance_ms(int(seconds * 1000))

    # Order stays open until timeout; after cancel, re-fetch reveals 0.04 filled!
    client = FakeLiveClient(
        create_responses=[
            {"id": "entry-race", "status": "open", "filled": 0.0},
            {"id": "sl-race", "status": "open", "filled": 0.0},
        ],
        fetch_responses=[
            {"id": "entry-race", "status": "open", "filled": 0.0},
            {"id": "entry-race", "status": "open", "filled": 0.0},
            {"id": "entry-race", "status": "canceled", "filled": 0.04, "average": 49999.0},
        ],
    )
    executor = LiveOrderExecutor(
        LiveExecutorConfig(limit_order_timeout_ms=500, poll_interval_ms=250),
        clock=clock,
        sleep=fake_sleep,
    )
    tel = await executor.execute_batch(
        client,
        _batch(),
        metadata=_metadata(),
        orderbook=_orderbook(clock.now),
        stop_loss_price=Decimal("49000.0"),
    )
    assert client.canceled_ids == ["entry-race"]
    assert tel.outcome == ExecutionOutcome.PARTIALLY_FILLED
    assert tel.filled_quantity == Decimal("0.04")
    assert tel.sl_protected is True
    assert client.created_orders[1]["amount"] == pytest.approx(0.04)
    # Filled below bid -> negative slippage bps (price improvement)
    assert tel.realized_slippage_bps is not None and tel.realized_slippage_bps < Decimal(0)


async def test_ambiguous_timeout_adopts_existing_order_and_avoids_duplicate() -> None:
    clock = FakeClock(datetime(2026, 12, 21, 16, 30, 0, tzinfo=UTC))

    async def fake_sleep(seconds: float) -> None:
        clock.advance_ms(int(seconds * 1000))

    cid = "dtc0123456789abcdef012345678"
    client = FakeLiveClient(
        create_responses=[
            RequestTimeout("network drop"),
            {"id": "sl-adopted", "status": "open"},
        ],
        open_orders=[
            {"id": "adopted-1", "symbol": "BTC/USDT:USDT", "clientOrderId": cid, "status": "open"}
        ],
        fetch_responses=[
            {"id": "adopted-1", "status": "closed", "filled": 0.1, "average": 50000.0},
        ],
    )
    executor = LiveOrderExecutor(clock=clock, sleep=fake_sleep)
    tel = await executor.execute_batch(
        client,
        _batch(client_oid=cid),
        metadata=_metadata(),
        orderbook=_orderbook(clock.now),
        stop_loss_price=Decimal("49000.0"),
    )
    assert tel.outcome == ExecutionOutcome.FILLED
    assert tel.exchange_order_id == "adopted-1"
    assert tel.sl_protected is True


async def test_sl_failure_trips_circuit_breaker_and_emergency_closes() -> None:
    clock = FakeClock(datetime(2026, 12, 21, 16, 30, 0, tzinfo=UTC))

    async def fake_sleep(seconds: float) -> None:
        clock.advance_ms(int(seconds * 1000))

    client = FakeLiveClient(
        create_responses=[
            {"id": "entry-nosl", "status": "closed", "filled": 0.1, "average": 50000.0},
        ],
        fail_stop_market=True,
    )
    executor = LiveOrderExecutor(
        LiveExecutorConfig(max_sl_retries=1, emergency_close_on_sl_failure=True),
        clock=clock,
        sleep=fake_sleep,
    )
    tel = await executor.execute_batch(
        client,
        _batch(),
        metadata=_metadata(),
        orderbook=_orderbook(clock.now),
        stop_loss_price=Decimal("49000.0"),
    )
    assert tel.outcome == ExecutionOutcome.EMERGENCY_CLOSED
    assert tel.sl_protected is False
    assert tel.emergency_close_order_id is not None
    assert executor.circuit_breaker.get_account_state("acc_1").tripped is True

    # Subsequent new entry on same account is blocked
    blocked = await executor.execute_batch(
        client,
        _batch(client_oid="dtc9999999999abcdef012345678"),
        metadata=_metadata(),
        orderbook=_orderbook(clock.now),
        stop_loss_price=Decimal("49000.0"),
    )
    assert blocked.outcome == ExecutionOutcome.BLOCKED_CIRCUIT_BREAKER


async def test_reconciliation_catches_unprotected_position_and_cancels_orphan_order() -> None:
    clock = FakeClock(datetime(2026, 12, 21, 16, 30, 0, tzinfo=UTC))
    client = FakeLiveClient(
        positions=[
            {"symbol": "BTC/USDT:USDT", "contracts": 0.2, "side": "long", "entryPrice": 50000.0}
        ],
        open_orders=[
            {
                "id": "orphan-sl-eth",
                "symbol": "ETH/USDT:USDT",
                "type": "stop_market",
                "reduceOnly": True,
                "remaining": 1.0,
            }
        ],
    )
    executor = LiveOrderExecutor(clock=clock)
    report = await executor.reconcile_account_state(client, "acc_1")

    assert report.orphan_orders_canceled == 1
    assert client.canceled_ids == ["orphan-sl-eth"]
    assert report.unprotected_positions == 1
    assert report.circuit_breaker_tripped is True
    finding_types = {f.finding_type for f in report.findings}
    assert ReconciliationFindingType.ORPHAN_PROTECTION_ORDER in finding_types
    assert ReconciliationFindingType.UNPROTECTED_POSITION in finding_types


async def test_post_only_rejection_and_drawdown_breaker() -> None:
    clock = FakeClock(datetime(2026, 12, 21, 16, 30, 0, tzinfo=UTC))
    client = FakeLiveClient(
        create_responses=[RuntimeError("Order would immediately trigger (Post Only)")]
    )
    breaker = CircuitBreaker(max_daily_drawdown_pct=Decimal("0.05"), clock=clock)
    executor = LiveOrderExecutor(circuit_breaker=breaker, clock=clock)

    tel = await executor.execute_batch(
        client,
        _batch(),
        metadata=_metadata(),
        orderbook=_orderbook(clock.now),
        stop_loss_price=Decimal("49000.0"),
    )
    assert tel.outcome == ExecutionOutcome.POST_ONLY_REJECTED
    assert breaker.get_account_state("acc_1").tripped is False

    # 6% intraday drawdown trips breaker automatically
    breaker.record_equity("acc_1", Decimal(10000))
    breaker.record_equity("acc_1", Decimal(9400))
    assert breaker.get_account_state("acc_1").tripped is True