import importlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.adapters import (
    CCXTFuturesAdapter,
    CCXTPrecisionMode,
    DataIntegrityError,
    FuturesAdapterConfig,
    InstrumentMetadata,
    MarketIsolationError,
    create_ccxt_futures_client,
)
from src.adapters.futures_parsers import (
    aggregate_orderbook_side_levels,
    parse_instrument_metadata,
    parse_timeframe_duration,
    resolve_precision_step,
    to_decimal,
    to_int_ms,
)

_NOW = datetime(2026, 12, 28, 10, 0, 0, tzinfo=UTC)


class _EdgeFakeClient:
    def __init__(
        self,
        *,
        markets: object = None,
        ohlcv: object = None,
        orderbook: object = None,
        funding: object = None,
        mark: object = None,
        precision_mode: int = CCXTPrecisionMode.TICK_SIZE,
    ) -> None:
        self.precisionMode: int = precision_mode
        self._markets = markets
        self._ohlcv = ohlcv
        self._orderbook = orderbook
        self._funding = funding
        self._mark = mark

    async def load_markets(self, reload: bool = False) -> Mapping[str, Mapping[str, object]]:
        return self._markets  # type: ignore[return-value]

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1m",
        since: int | None = None,
        limit: int | None = None,
    ) -> Sequence[Sequence[object]]:
        return self._ohlcv  # type: ignore[return-value]

    async def fetch_order_book(
        self,
        symbol: str,
        limit: int | None = None,
    ) -> Mapping[str, object]:
        return self._orderbook  # type: ignore[return-value]

    async def fetch_funding_rate(self, symbol: str) -> Mapping[str, object]:
        return self._funding  # type: ignore[return-value]

    async def fetch_mark_price(self, symbol: str) -> Mapping[str, object]:
        return self._mark  # type: ignore[return-value]

    async def close(self) -> None:
        return None


def _meta() -> InstrumentMetadata:
    return InstrumentMetadata(
        symbol="BTC/USDT:USDT",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contract_size=Decimal(1),
        quantity_step=Decimal("0.001"),
        price_tick=Decimal("0.1"),
    )


def test_config_and_metadata_edge_validations() -> None:
    with pytest.raises(ValueError, match="max_backoff_ms"):
        FuturesAdapterConfig(exchange_id="binanceusdm", base_backoff_ms=500, max_backoff_ms=100)
    with pytest.raises(ValueError, match="valid currency"):
        FuturesAdapterConfig(exchange_id="binanceusdm", allowed_settle_currencies=("   ",))

    meta = _meta()
    assert meta.round_quantity_floor(Decimal(-1)) == Decimal(0)
    with pytest.raises(ValueError, match="> 0"):
        meta.round_price_to_tick(Decimal(0))
    with pytest.raises(ValueError, match="non-positive"):
        meta.round_price_to_tick(Decimal("0.01"), rounding="down")
    with pytest.raises(DataIntegrityError):
        meta.normalize_orderbook_base_qty(Decimal(0), qty_is_contracts=False)


def test_parser_edge_cases_and_timeframe_durations() -> None:
    assert to_decimal(Decimal("1.5"), "d") == Decimal("1.5")
    assert to_decimal(10, "i") == Decimal(10)
    assert to_decimal("2.25", "s") == Decimal("2.25")
    for bad in (True, None, float("nan"), "", "abc", []):
        with pytest.raises(DataIntegrityError):
            to_decimal(bad, "x")
    with pytest.raises(DataIntegrityError):
        to_int_ms(True, "ts")
    with pytest.raises(DataIntegrityError):
        to_int_ms(float("inf"), "ts")

    with pytest.raises(DataIntegrityError):
        resolve_precision_step(None, CCXTPrecisionMode.TICK_SIZE, "p")
    with pytest.raises(DataIntegrityError):
        resolve_precision_step(0, CCXTPrecisionMode.TICK_SIZE, "p")
    with pytest.raises(DataIntegrityError):
        resolve_precision_step(True, CCXTPrecisionMode.DECIMAL_PLACES, "p")
    with pytest.raises(DataIntegrityError):
        resolve_precision_step(1.5, CCXTPrecisionMode.DECIMAL_PLACES, "p")
    with pytest.raises(DataIntegrityError):
        resolve_precision_step(25, CCXTPrecisionMode.DECIMAL_PLACES, "p")
    with pytest.raises(MarketIsolationError):
        resolve_precision_step(5, CCXTPrecisionMode.SIGNIFICANT_DIGITS, "p")

    assert parse_timeframe_duration("1h") == timedelta(hours=1)
    assert parse_timeframe_duration("2d") == timedelta(days=2)
    assert parse_timeframe_duration("1w") == timedelta(weeks=1)
    assert parse_timeframe_duration("1M") == timedelta(days=31)
    with pytest.raises(ValueError, match="Invalid candle timeframe"):
        parse_timeframe_duration("bad")

    with pytest.raises(MarketIsolationError, match="option"):
        parse_instrument_metadata(
            "BTC/USDT:USDT",
            {"swap": True, "linear": True, "option": True, "base": "BTC", "quote": "USDT", "settle": "USDT"},
            precision_mode=CCXTPrecisionMode.TICK_SIZE,
            allowed_settle=frozenset({"USDT"}),
        )
    with pytest.raises(MarketIsolationError, match="missing base"):
        parse_instrument_metadata(
            "BTC/USDT:USDT",
            {"swap": True, "linear": True, "base": "", "quote": "USDT", "settle": "USDT"},
            precision_mode=CCXTPrecisionMode.TICK_SIZE,
            allowed_settle=frozenset({"USDT"}),
        )
    with pytest.raises(DataIntegrityError, match="contractSize"):
        parse_instrument_metadata(
            "BTC/USDT:USDT",
            {
                "swap": True,
                "linear": True,
                "base": "BTC",
                "quote": "USDT",
                "settle": "USDT",
                "contractSize": 0,
                "precision": {"amount": 0.001, "price": 0.1},
            },
            precision_mode=CCXTPrecisionMode.TICK_SIZE,
            allowed_settle=frozenset({"USDT"}),
        )

    meta = _meta()
    with pytest.raises(DataIntegrityError):
        aggregate_orderbook_side_levels(
            "bad", side_name="bids", metadata=meta, qty_is_contracts=False, descending=True
        )
    with pytest.raises(DataIntegrityError):
        aggregate_orderbook_side_levels(
            [[100.0]], side_name="bids", metadata=meta, qty_is_contracts=False, descending=True
        )
    with pytest.raises(DataIntegrityError):
        aggregate_orderbook_side_levels(
            [[-1.0, 1.0]], side_name="bids", metadata=meta, qty_is_contracts=False, descending=True
        )
    with pytest.raises(DataIntegrityError):
        aggregate_orderbook_side_levels(
            [], side_name="bids", metadata=meta, qty_is_contracts=False, descending=True
        )


async def test_adapter_edge_errors_and_no_timestamp_fallback() -> None:
    cfg = FuturesAdapterConfig(
        exchange_id="binanceusdm",
        require_exchange_timestamp=False,
        max_spread_pct=Decimal("0.001"),
    )
    meta = _meta()

    # Non-mapping responses
    bad_adapter = CCXTFuturesAdapter(
        _EdgeFakeClient(markets="bad", ohlcv="bad", orderbook="bad", funding="bad", mark="bad"),
        cfg,
        clock=lambda: _NOW,
    )
    assert bad_adapter.config == cfg
    with pytest.raises(DataIntegrityError):
        await bad_adapter.load_instrument_metadata("BTC/USDT:USDT")
    with pytest.raises(MarketIsolationError):
        await CCXTFuturesAdapter(_EdgeFakeClient(markets={}), cfg).load_instrument_metadata(
            "BTC/USDT:USDT"
        )
    with pytest.raises(ValueError, match="limit"):
        await bad_adapter.fetch_candles("BTC/USDT:USDT", limit=0)
    with pytest.raises(DataIntegrityError):
        await bad_adapter.fetch_candles("BTC/USDT:USDT")
    with pytest.raises(DataIntegrityError):
        await bad_adapter.fetch_orderbook_snapshot("BTC/USDT:USDT", metadata=meta)
    with pytest.raises(DataIntegrityError):
        await bad_adapter.fetch_funding_rate("BTC/USDT:USDT")
    with pytest.raises(DataIntegrityError):
        await bad_adapter.fetch_mark_price("BTC/USDT:USDT")

    # Malformed OHLCV & orderbook missing timestamp fallback + abnormal spread
    ob_ok = {"bids": [[10000.0, 1.0]], "asks": [[10005.0, 1.0]]}
    fb_adapter = CCXTFuturesAdapter(
        _EdgeFakeClient(
            ohlcv=[[1, 2]],
            orderbook=ob_ok,
            funding={"fundingRate": None},
            mark={"markPrice": 0},
        ),
        cfg,
        clock=lambda: _NOW,
    )
    with pytest.raises(DataIntegrityError, match="Malformed"):
        await fb_adapter.fetch_candles("BTC/USDT:USDT")
    ob_res = await fb_adapter.fetch_orderbook_snapshot("BTC/USDT:USDT", metadata=meta)
    assert ob_res.age_ms == 0 and ob_res.raw_timestamp_ms is None
    with pytest.raises(DataIntegrityError, match="Funding rate missing"):
        await fb_adapter.fetch_funding_rate("BTC/USDT:USDT")
    with pytest.raises(DataIntegrityError, match="Mark price must be > 0"):
        await fb_adapter.fetch_mark_price("BTC/USDT:USDT")

    wide_adapter = CCXTFuturesAdapter(
        _EdgeFakeClient(orderbook={"bids": [[100.0, 1.0]], "asks": [[105.0, 1.0]]}),
        cfg,
        clock=lambda: _NOW,
    )
    with pytest.raises(DataIntegrityError, match="Abnormal spread"):
        await wide_adapter.fetch_orderbook_snapshot("BTC/USDT:USDT", metadata=meta)


def test_create_ccxt_futures_client_demo_sandbox_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, object]] = []

    class _MockExchange:
        def __init__(self, params: dict[str, object]) -> None:
            calls.append(("init", params))

        def enable_demo_trading(self, enabled: bool) -> None:
            calls.append(("demo", enabled))

        def set_sandbox_mode(self, enabled: bool) -> None:
            calls.append(("sandbox", enabled))

    fake_mod = SimpleNamespace(binanceusdm=_MockExchange, bybit=_MockExchange)
    monkeypatch.setattr(importlib, "import_module", lambda _name: fake_mod)

    create_ccxt_futures_client(
        "binanceusdm",
        api_key="k",
        secret="s",
        password="p",
        demo_trading=True,
    )
    assert ("demo", True) in calls

    create_ccxt_futures_client("bybit", sandbox=True)
    assert ("sandbox", True) in calls

    with pytest.raises(MarketIsolationError, match="Unsupported"):
        create_ccxt_futures_client("nope_cex")