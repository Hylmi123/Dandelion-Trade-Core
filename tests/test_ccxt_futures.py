from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.adapters import (
    CCXTFuturesAdapter,
    CCXTPrecisionMode,
    DataIntegrityError,
    ExchangeFatalError,
    ExchangeRetryableError,
    FuturesAdapterConfig,
    MarketIsolationError,
)
from src.indicators.talib_wrapper import calculate_orderbook_imbalance
from src.models.schemas import MarketType

_FIXED_NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
_FIXED_NOW_MS = int(_FIXED_NOW.timestamp() * 1000)


class RateLimitExceeded(Exception):
    """Simulated CCXT RateLimitExceeded exception."""


class AuthenticationError(Exception):
    """Simulated CCXT AuthenticationError exception."""


class FakeCCXTClient:
    def __init__(
        self,
        *,
        precision_mode: int = CCXTPrecisionMode.TICK_SIZE,
        markets: Mapping[str, Mapping[str, object]] | None = None,
        ohlcv_rows: Sequence[Sequence[object]] | None = None,
        orderbook: Mapping[str, object] | None = None,
        funding_rate: Mapping[str, object] | None = None,
        mark_price: Mapping[str, object] | None = None,
        fail_sequence: list[Exception] | None = None,
    ) -> None:
        self.precisionMode: int = precision_mode
        self._markets = markets or {}
        self._ohlcv_rows = ohlcv_rows or []
        self._orderbook = orderbook or {}
        self._funding_rate = funding_rate or {}
        self._mark_price = mark_price or {}
        self._fail_sequence = list(fail_sequence or [])
        self.closed = False
        self.load_markets_calls = 0

    def _maybe_fail(self) -> None:
        if self._fail_sequence:
            raise self._fail_sequence.pop(0)

    async def load_markets(self, reload: bool = False) -> Mapping[str, Mapping[str, object]]:
        self.load_markets_calls += 1
        self._maybe_fail()
        return self._markets

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1m",
        since: int | None = None,
        limit: int | None = None,
    ) -> Sequence[Sequence[object]]:
        self._maybe_fail()
        return self._ohlcv_rows

    async def fetch_order_book(
        self,
        symbol: str,
        limit: int | None = None,
    ) -> Mapping[str, object]:
        self._maybe_fail()
        return self._orderbook

    async def fetch_funding_rate(self, symbol: str) -> Mapping[str, object]:
        self._maybe_fail()
        return self._funding_rate

    async def fetch_mark_price(self, symbol: str) -> Mapping[str, object]:
        self._maybe_fail()
        return self._mark_price

    async def close(self) -> None:
        self.closed = True


def _linear_btc_market(
    *,
    amount_prec: object = 0.001,
    price_prec: object = 0.1,
    contract_size: object = 1.0,
    min_notional: object = 5.0,
) -> dict[str, object]:
    return {
        "symbol": "BTC/USDT:USDT",
        "base": "BTC",
        "quote": "USDT",
        "settle": "USDT",
        "active": True,
        "spot": False,
        "swap": True,
        "option": False,
        "linear": True,
        "inverse": False,
        "contractSize": contract_size,
        "precision": {"amount": amount_prec, "price": price_prec},
        "limits": {
            "amount": {"min": 0.001, "max": 100.0},
            "cost": {"min": min_notional},
            "leverage": {"max": 125},
        },
        "maker": 0.0002,
        "taker": 0.0005,
    }


def _make_adapter(
    client: FakeCCXTClient,
    *,
    orderbook_qty_is_contracts: bool = False,
    max_orderbook_age_ms: int = 5_000,
    require_exchange_timestamp: bool = True,
    max_retries: int = 3,
    sleep_log: list[float] | None = None,
) -> CCXTFuturesAdapter:
    async def fake_sleep(seconds: float) -> None:
        if sleep_log is not None:
            sleep_log.append(seconds)

    config = FuturesAdapterConfig(
        exchange_id="binanceusdm",
        max_orderbook_age_ms=max_orderbook_age_ms,
        require_exchange_timestamp=require_exchange_timestamp,
        orderbook_qty_is_contracts=orderbook_qty_is_contracts,
        max_retries=max_retries,
        base_backoff_ms=100,
        max_backoff_ms=1_000,
    )
    return CCXTFuturesAdapter(
        client,
        config,
        clock=lambda: _FIXED_NOW,
        sleep=fake_sleep,
        rng=random.Random(42),
    )


async def test_load_metadata_tick_size_and_decimal_rounding() -> None:
    client = FakeCCXTClient(
        precision_mode=CCXTPrecisionMode.TICK_SIZE,
        markets={"BTC/USDT:USDT": _linear_btc_market(amount_prec=0.001, price_prec=0.25)},
    )
    async with _make_adapter(client) as adapter:
        meta = await adapter.load_instrument_metadata("BTC/USDT:USDT")
        assert meta.market_type == MarketType.CEX_PERPETUAL_FUTURES
        assert meta.quantity_step == Decimal("0.001")
        assert meta.price_tick == Decimal("0.25")
        assert meta.min_notional_usdt == Decimal("5.0")
        assert meta.maker_fee == Decimal("0.0002")
        assert meta.taker_fee == Decimal("0.0005")
        assert meta.max_leverage == Decimal(125)

        assert meta.round_quantity_floor(Decimal("1.2399")) == Decimal("1.239")
        assert meta.round_price_to_tick(Decimal("50000.37"), rounding="down") == Decimal("50000.25")
        assert meta.round_price_to_tick(Decimal("50000.26"), rounding="up") == Decimal("50000.50")

        # Cached on second fetch
        await adapter.load_instrument_metadata("BTC/USDT:USDT")
        assert client.load_markets_calls == 1

    assert client.closed is True


async def test_load_metadata_decimal_places_mode() -> None:
    client = FakeCCXTClient(
        precision_mode=CCXTPrecisionMode.DECIMAL_PLACES,
        markets={"BTC/USDT:USDT": _linear_btc_market(amount_prec=3, price_prec=1)},
    )
    adapter = _make_adapter(client)
    meta = await adapter.load_instrument_metadata("BTC/USDT:USDT")
    assert meta.quantity_step == Decimal("0.001")
    assert meta.price_tick == Decimal("0.1")


@pytest.mark.parametrize(
    "symbol,market_override",
    [
        ("BTC/USDT", {"swap": False, "spot": True}),
        ("BTC/USD:BTC", {"linear": False, "inverse": True, "settle": "BTC"}),
        ("BTC/USDT:USDT", {"active": False}),
        ("BTC/USDT:USDT", {"swap": False}),
        ("BTC/USDT:USDC", {"settle": "USDC"}),
    ],
)
async def test_market_isolation_rejects_invalid_markets(
    symbol: str,
    market_override: dict[str, object],
) -> None:
    market = _linear_btc_market()
    market.update(market_override)
    client = FakeCCXTClient(markets={symbol: market})
    adapter = _make_adapter(client)

    with pytest.raises(MarketIsolationError):
        await adapter.load_instrument_metadata(symbol)


async def test_fetch_candles_sorts_deduplicates_and_excludes_unclosed() -> None:
    t0 = _FIXED_NOW - timedelta(minutes=3)
    t1 = _FIXED_NOW - timedelta(minutes=2)
    t2 = _FIXED_NOW - timedelta(minutes=1)
    forming = _FIXED_NOW - timedelta(seconds=30)

    rows = [
        [int(t2.timestamp() * 1000), 102.0, 105.0, 101.0, 104.0, 10.0],
        [int(t0.timestamp() * 1000), 100.0, 102.0, 99.0, 101.0, 5.0],
        [int(t1.timestamp() * 1000), 101.0, 103.0, 100.0, 102.0, 7.0],
        [int(t1.timestamp() * 1000), 101.0, 104.0, 100.0, 103.5, 9.0],  # duplicate wins
        [int(forming.timestamp() * 1000), 104.0, 106.0, 103.0, 105.0, 2.0],  # unclosed
    ]
    client = FakeCCXTClient(ohlcv_rows=rows)
    adapter = _make_adapter(client)

    candles = await adapter.fetch_candles("BTC/USDT:USDT", timeframe="1m", exclude_unclosed=True)
    assert len(candles) == 3
    assert [c.timestamp for c in candles] == [t0, t1, t2]
    assert candles[1].close == pytest.approx(103.5)
    assert candles[1].volume == pytest.approx(9.0)


async def test_fetch_orderbook_aggregates_sorts_scales_contracts_and_integrates_phase1() -> None:
    # Unsorted levels + duplicate price + contractSize=0.01
    ob_payload: dict[str, object] = {
        "timestamp": _FIXED_NOW_MS - 500,
        "bids": [[999.0, 100], [1000.0, 50], [1000.0, 50]],  # best bid=1000 qty=100*0.01=1.0
        "asks": [[1002.0, 200], [1001.0, 100]],               # best ask=1001 qty=100*0.01=1.0
    }
    client = FakeCCXTClient(
        markets={"BTC/USDT:USDT": _linear_btc_market(contract_size=0.01)},
        orderbook=ob_payload,
    )
    adapter = _make_adapter(client, orderbook_qty_is_contracts=True)

    validated = await adapter.fetch_orderbook_snapshot("BTC/USDT:USDT", limit=10)
    assert validated.best_bid == Decimal(1000)
    assert validated.best_ask == Decimal(1001)
    assert validated.age_ms == 500
    assert validated.snapshot.bids[0].price == 1000.0
    assert validated.snapshot.bids[0].quantity == pytest.approx(1.0)
    assert validated.snapshot.asks[0].price == 1001.0

    # Directly compatible with locked Phase 1 imbalance calculation
    imb = calculate_orderbook_imbalance(validated.snapshot, spread_band_pct=0.005)
    assert imb.available_bid_liquidity_usdt == pytest.approx(1999.0)
    assert imb.available_ask_liquidity_usdt == pytest.approx(3005.0)


async def test_fetch_orderbook_rejects_stale_future_and_crossed_books() -> None:
    markets = {"BTC/USDT:USDT": _linear_btc_market()}

    stale_client = FakeCCXTClient(
        markets=markets,
        orderbook={"timestamp": _FIXED_NOW_MS - 10_000, "bids": [[100, 1]], "asks": [[101, 1]]},
    )
    with pytest.raises(DataIntegrityError, match="Stale"):
        await _make_adapter(stale_client, max_orderbook_age_ms=5_000).fetch_orderbook_snapshot(
            "BTC/USDT:USDT"
        )

    future_client = FakeCCXTClient(
        markets=markets,
        orderbook={"timestamp": _FIXED_NOW_MS + 5_000, "bids": [[100, 1]], "asks": [[101, 1]]},
    )
    with pytest.raises(DataIntegrityError, match="future"):
        await _make_adapter(future_client).fetch_orderbook_snapshot("BTC/USDT:USDT")

    crossed_client = FakeCCXTClient(
        markets=markets,
        orderbook={"timestamp": _FIXED_NOW_MS - 100, "bids": [[102, 1]], "asks": [[101, 1]]},
    )
    with pytest.raises(DataIntegrityError, match="Crossed"):
        await _make_adapter(crossed_client).fetch_orderbook_snapshot("BTC/USDT:USDT")


async def test_retry_backoff_is_deterministic_and_stops_on_fatal() -> None:
    sleep_log: list[float] = []
    retry_client = FakeCCXTClient(
        markets={"BTC/USDT:USDT": _linear_btc_market()},
        fail_sequence=[RateLimitExceeded("429"), RateLimitExceeded("429")],
    )
    adapter = _make_adapter(retry_client, max_retries=2, sleep_log=sleep_log)
    meta = await adapter.load_instrument_metadata("BTC/USDT:USDT")
    assert meta.symbol == "BTC/USDT:USDT"
    assert len(sleep_log) == 2
    assert sleep_log[1] > sleep_log[0]

    # Exhausts retries -> ExchangeRetryableError
    exhausted_client = FakeCCXTClient(
        markets={"BTC/USDT:USDT": _linear_btc_market()},
        fail_sequence=[RateLimitExceeded("1"), RateLimitExceeded("2")],
    )
    with pytest.raises(ExchangeRetryableError):
        await _make_adapter(exhausted_client, max_retries=1).load_instrument_metadata(
            "BTC/USDT:USDT"
        )

    # Fatal auth error -> no retry
    fatal_sleep: list[float] = []
    fatal_client = FakeCCXTClient(
        markets={"BTC/USDT:USDT": _linear_btc_market()},
        fail_sequence=[AuthenticationError("bad key")],
    )
    with pytest.raises(ExchangeFatalError):
        await _make_adapter(fatal_client, max_retries=3, sleep_log=fatal_sleep).load_instrument_metadata(
            "BTC/USDT:USDT"
        )
    assert fatal_sleep == []


async def test_fetch_futures_market_state() -> None:
    client = FakeCCXTClient(
        markets={"BTC/USDT:USDT": _linear_btc_market()},
        orderbook={"timestamp": _FIXED_NOW_MS - 200, "bids": [[50000, 1]], "asks": [[50010, 1]]},
        mark_price={"timestamp": _FIXED_NOW_MS, "markPrice": 50005.0, "indexPrice": 50000.0},
        funding_rate={
            "timestamp": _FIXED_NOW_MS,
            "fundingRate": 0.0001,
            "markPrice": 50005.0,
            "indexPrice": 50000.0,
            "nextFundingTimestamp": _FIXED_NOW_MS + 28_800_000,
        },
    )
    adapter = _make_adapter(client)
    state = await adapter.fetch_futures_market_state("BTC/USDT:USDT")
    assert state.mark_price.basis_pct == Decimal("0.0001")
    assert state.funding_rate.funding_rate == Decimal("0.0001")
    assert state.orderbook.mid_price == Decimal(50005)