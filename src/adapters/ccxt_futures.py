import asyncio
import importlib
import logging
import random
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Self, cast

from src.adapters.futures_models import (
    CCXTFuturesClientProtocol,
    CCXTPrecisionMode,
    ClockFn,
    DataIntegrityError,
    ExchangeFatalError,
    ExchangeRetryableError,
    FundingRateInfo,
    FuturesAdapterConfig,
    FuturesAdapterError,
    FuturesMarketState,
    InstrumentMetadata,
    MarketIsolationError,
    MarkPriceInfo,
    PriceRoundingMode,
    SleepFn,
    ValidatedOrderbook,
)
from src.adapters.futures_parsers import (
    aggregate_orderbook_side_levels,
    classify_exchange_exception,
    ensure_utc,
    ms_to_utc,
    parse_instrument_metadata,
    parse_timeframe_duration,
    to_decimal,
    to_int_ms,
    to_optional_decimal,
    utc_now,
    validate_symbol_format,
)
from src.adapters.venue_drivers import UnknownVenueDriverError, build_ccxt_client_options
from src.models.schemas import Candle, OrderbookLevel, OrderbookSnapshot

__all__ = [
    "CCXTFuturesAdapter",
    "CCXTFuturesClientProtocol",
    "CCXTPrecisionMode",
    "ClockFn",
    "DataIntegrityError",
    "ExchangeFatalError",
    "ExchangeRetryableError",
    "FundingRateInfo",
    "FuturesAdapterConfig",
    "FuturesAdapterError",
    "FuturesMarketState",
    "InstrumentMetadata",
    "MarkPriceInfo",
    "MarketIsolationError",
    "PriceRoundingMode",
    "SleepFn",
    "ValidatedOrderbook",
    "create_ccxt_futures_client",
]

logger = logging.getLogger(__name__)


class CCXTFuturesAdapter:
    """Async deterministic adapter strictly isolated to CEX linear perpetual futures."""

    def __init__(
        self,
        client: CCXTFuturesClientProtocol,
        config: FuturesAdapterConfig,
        *,
        clock: ClockFn | None = None,
        sleep: SleepFn | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._client = client
        self._config = config
        self._clock: ClockFn = clock or utc_now
        self._sleep: SleepFn = sleep or asyncio.sleep
        self._rng: random.Random = rng or random.Random()
        self._allowed_settle: frozenset[str] = frozenset(
            c.upper().strip() for c in config.allowed_settle_currencies
        )
        self._metadata_cache: dict[str, InstrumentMetadata] = {}

    @property
    def config(self) -> FuturesAdapterConfig:
        return self._config

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.close()

    async def _call_with_retry(
        self,
        operation_name: str,
        fn: Callable[[], Awaitable[object]],
    ) -> object:
        max_attempts = self._config.max_retries + 1
        last_error: ExchangeRetryableError | None = None

        for attempt in range(max_attempts):
            try:
                return await fn()
            except Exception as exc:
                classified = classify_exchange_exception(exc)
                if not isinstance(classified, ExchangeRetryableError):
                    raise classified from exc
                last_error = classified
                if attempt >= self._config.max_retries:
                    break
                raw_delay_ms = min(
                    self._config.max_backoff_ms,
                    self._config.base_backoff_ms * (2**attempt),
                )
                jitter_factor = 0.8 + (self._rng.random() * 0.4)
                delay_seconds = (raw_delay_ms * jitter_factor) / 1000.0
                logger.warning(
                    "Retrying exchange call",
                    extra={
                        "exchange_id": self._config.exchange_id,
                        "operation": operation_name,
                        "attempt": attempt + 1,
                        "max_attempts": max_attempts,
                        "delay_s": round(delay_seconds, 4),
                    },
                )
                await self._sleep(delay_seconds)

        assert last_error is not None
        raise ExchangeRetryableError(
            f"{operation_name} failed after {max_attempts} attempts: {last_error}"
        ) from last_error

    async def load_instrument_metadata(
        self,
        symbol: str,
        *,
        reload: bool = False,
    ) -> InstrumentMetadata:
        validate_symbol_format(symbol)
        if not reload and symbol in self._metadata_cache:
            return self._metadata_cache[symbol]

        raw_markets = await self._call_with_retry(
            "load_markets",
            lambda: self._client.load_markets(reload=reload),
        )
        if not isinstance(raw_markets, Mapping):
            raise DataIntegrityError("load_markets() returned a non-mapping response.")
        market_obj = raw_markets.get(symbol)
        if not isinstance(market_obj, Mapping):
            raise MarketIsolationError(
                f"Symbol '{symbol}' not found on exchange '{self._config.exchange_id}'."
            )

        metadata = parse_instrument_metadata(
            symbol,
            cast(Mapping[str, object], market_obj),
            precision_mode=int(self._client.precisionMode),
            allowed_settle=self._allowed_settle,
        )
        self._metadata_cache[symbol] = metadata
        return metadata

    async def fetch_candles(
        self,
        symbol: str,
        timeframe: str = "1m",
        *,
        since_ms: int | None = None,
        limit: int = 250,
        exclude_unclosed: bool = True,
    ) -> tuple[Candle, ...]:
        validate_symbol_format(symbol)
        if limit <= 0:
            raise ValueError(f"limit must be >= 1, got {limit}.")
        tf_duration = parse_timeframe_duration(timeframe)
        now_utc = ensure_utc(self._clock(), "clock()")

        raw_rows = await self._call_with_retry(
            "fetch_ohlcv",
            lambda: self._client.fetch_ohlcv(
                symbol,
                timeframe=timeframe,
                since=since_ms,
                limit=limit,
            ),
        )
        if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
            raise DataIntegrityError("fetch_ohlcv() returned an invalid sequence.")

        by_timestamp: dict[datetime, Candle] = {}
        for row in raw_rows:
            if not isinstance(row, Sequence) or len(row) < 6:
                raise DataIntegrityError(f"Malformed OHLCV row for '{symbol}': {row!r}.")
            open_dt = ms_to_utc(to_int_ms(row[0], "ohlcv.timestamp"))
            if exclude_unclosed and (open_dt + tf_duration) > now_utc:
                continue

            open_p = to_decimal(row[1], "ohlcv.open")
            high_p = to_decimal(row[2], "ohlcv.high")
            low_p = to_decimal(row[3], "ohlcv.low")
            close_p = to_decimal(row[4], "ohlcv.close")
            volume = to_decimal(row[5], "ohlcv.volume")

            if min(open_p, high_p, low_p, close_p) <= Decimal(0) or volume < Decimal(0):
                raise DataIntegrityError(
                    f"Non-positive OHLC or negative volume for '{symbol}' at {open_dt.isoformat()}."
                )
            if high_p < max(open_p, close_p, low_p) or low_p > min(open_p, close_p, high_p):
                raise DataIntegrityError(
                    f"Invalid OHLC bounds for '{symbol}' at {open_dt.isoformat()}: "
                    f"O={open_p}, H={high_p}, L={low_p}, C={close_p}."
                )

            by_timestamp[open_dt] = Candle(
                symbol=symbol,
                timeframe=timeframe,
                timestamp=open_dt,
                open=float(open_p),
                high=float(high_p),
                low=float(low_p),
                close=float(close_p),
                volume=float(volume),
            )

        return tuple(by_timestamp[ts] for ts in sorted(by_timestamp))

    async def fetch_orderbook_snapshot(
        self,
        symbol: str,
        *,
        limit: int = 50,
        metadata: InstrumentMetadata | None = None,
    ) -> ValidatedOrderbook:
        if limit <= 0:
            raise ValueError(f"limit must be >= 1, got {limit}.")
        inst = metadata or await self.load_instrument_metadata(symbol)
        if inst.symbol != symbol:
            raise ValueError(
                f"InstrumentMetadata symbol '{inst.symbol}' does not match requested '{symbol}'."
            )

        raw_book = await self._call_with_retry(
            "fetch_order_book",
            lambda: self._client.fetch_order_book(symbol, limit=limit),
        )
        if not isinstance(raw_book, Mapping):
            raise DataIntegrityError("fetch_order_book() returned a non-mapping response.")

        now_utc = ensure_utc(self._clock(), "clock()")
        raw_ts_obj = raw_book.get("timestamp")
        if raw_ts_obj is None:
            if self._config.require_exchange_timestamp:
                raise DataIntegrityError(
                    f"Orderbook for '{symbol}' missing required exchange timestamp."
                )
            ob_timestamp = now_utc
            raw_timestamp_ms: int | None = None
            age_ms = 0
        else:
            raw_timestamp_ms = to_int_ms(raw_ts_obj, "orderbook.timestamp")
            ob_timestamp = ms_to_utc(raw_timestamp_ms)
            age_ms = int((now_utc - ob_timestamp).total_seconds() * 1000.0)
            if age_ms > self._config.max_orderbook_age_ms:
                raise DataIntegrityError(
                    f"Stale orderbook for '{symbol}': age={age_ms}ms > "
                    f"max_orderbook_age_ms={self._config.max_orderbook_age_ms}ms."
                )
            if age_ms < -self._config.max_future_skew_ms:
                raise DataIntegrityError(
                    f"Orderbook timestamp for '{symbol}' is in the future beyond skew limit: "
                    f"age={age_ms}ms < -{self._config.max_future_skew_ms}ms."
                )

        bids_dec = aggregate_orderbook_side_levels(
            raw_book.get("bids"),
            side_name="bids",
            metadata=inst,
            qty_is_contracts=self._config.orderbook_qty_is_contracts,
            descending=True,
        )
        asks_dec = aggregate_orderbook_side_levels(
            raw_book.get("asks"),
            side_name="asks",
            metadata=inst,
            qty_is_contracts=self._config.orderbook_qty_is_contracts,
            descending=False,
        )

        best_bid = bids_dec[0][0]
        best_ask = asks_dec[0][0]
        if best_bid >= best_ask:
            raise DataIntegrityError(
                f"Crossed or locked orderbook for '{symbol}': "
                f"best_bid={best_bid} >= best_ask={best_ask}."
            )

        mid_price = (best_bid + best_ask) / Decimal(2)
        spread_pct = (best_ask - best_bid) / mid_price
        if self._config.max_spread_pct is not None and spread_pct > self._config.max_spread_pct:
            raise DataIntegrityError(
                f"Abnormal spread for '{symbol}': spread_pct={spread_pct:.6f} > "
                f"max_spread_pct={self._config.max_spread_pct}."
            )

        snapshot = OrderbookSnapshot(
            symbol=symbol,
            timestamp=ob_timestamp,
            bids=tuple(OrderbookLevel(price=float(p), quantity=float(q)) for p, q in bids_dec),
            asks=tuple(OrderbookLevel(price=float(p), quantity=float(q)) for p, q in asks_dec),
        )
        return ValidatedOrderbook(
            snapshot=snapshot,
            best_bid=best_bid,
            best_ask=best_ask,
            mid_price=mid_price,
            spread_pct=spread_pct,
            age_ms=age_ms,
            raw_timestamp_ms=raw_timestamp_ms,
        )

    async def fetch_funding_rate(self, symbol: str) -> FundingRateInfo:
        validate_symbol_format(symbol)
        raw = await self._call_with_retry(
            "fetch_funding_rate",
            lambda: self._client.fetch_funding_rate(symbol),
        )
        if not isinstance(raw, Mapping):
            raise DataIntegrityError("fetch_funding_rate() returned a non-mapping response.")
        rate_raw = raw.get("fundingRate")
        if rate_raw is None:
            raise DataIntegrityError(f"Funding rate missing for '{symbol}'.")
        funding_rate = to_decimal(rate_raw, "fundingRate")
        ts_obj = raw.get("timestamp")
        timestamp = (
            ensure_utc(self._clock(), "clock()")
            if ts_obj is None
            else ms_to_utc(to_int_ms(ts_obj, "fundingRate.timestamp"))
        )
        next_ts_obj = raw.get("nextFundingTimestamp")
        next_funding_ts = (
            None
            if next_ts_obj is None
            else ms_to_utc(to_int_ms(next_ts_obj, "nextFundingTimestamp"))
        )
        return FundingRateInfo(
            symbol=symbol,
            timestamp=timestamp,
            funding_rate=funding_rate,
            mark_price=to_optional_decimal(raw.get("markPrice"), "fundingRate.markPrice"),
            index_price=to_optional_decimal(raw.get("indexPrice"), "fundingRate.indexPrice"),
            next_funding_timestamp=next_funding_ts,
        )

    async def fetch_mark_price(self, symbol: str) -> MarkPriceInfo:
        validate_symbol_format(symbol)
        raw = await self._call_with_retry(
            "fetch_mark_price",
            lambda: self._client.fetch_mark_price(symbol),
        )
        if not isinstance(raw, Mapping):
            raise DataIntegrityError("fetch_mark_price() returned a non-mapping response.")
        mark_raw = raw.get("markPrice")
        if mark_raw is None:
            raise DataIntegrityError(f"Mark price missing for '{symbol}'.")
        mark_price = to_decimal(mark_raw, "markPrice")
        if mark_price <= Decimal(0):
            raise DataIntegrityError(f"Mark price must be > 0 for '{symbol}', got {mark_price}.")
        index_price = to_optional_decimal(raw.get("indexPrice"), "indexPrice")
        if index_price is not None and index_price <= Decimal(0):
            raise DataIntegrityError(f"Index price must be > 0 for '{symbol}', got {index_price}.")
        basis_pct = (mark_price - index_price) / index_price if index_price is not None else None
        ts_obj = raw.get("timestamp")
        timestamp = (
            ensure_utc(self._clock(), "clock()")
            if ts_obj is None
            else ms_to_utc(to_int_ms(ts_obj, "markPrice.timestamp"))
        )
        return MarkPriceInfo(
            symbol=symbol,
            timestamp=timestamp,
            mark_price=mark_price,
            index_price=index_price,
            basis_pct=basis_pct,
        )

    async def fetch_futures_market_state(
        self,
        symbol: str,
        *,
        orderbook_limit: int = 50,
    ) -> FuturesMarketState:
        metadata = await self.load_instrument_metadata(symbol)
        orderbook = await self.fetch_orderbook_snapshot(
            symbol,
            limit=orderbook_limit,
            metadata=metadata,
        )
        mark_price = await self.fetch_mark_price(symbol)
        funding_rate = await self.fetch_funding_rate(symbol)
        return FuturesMarketState(
            metadata=metadata,
            orderbook=orderbook,
            mark_price=mark_price,
            funding_rate=funding_rate,
        )


def create_ccxt_futures_client(
    exchange_id: str,
    *,
    api_key: str | None = None,
    secret: str | None = None,
    password: str | None = None,
    sandbox: bool = False,
    demo_trading: bool = False,
    timeout_ms: int = 10_000,
) -> CCXTFuturesClientProtocol:
    """Instantiate a ccxt.async_support client hard-locked to defaultType='swap'."""
    ccxt_async = importlib.import_module("ccxt.async_support")
    exchange_cls = getattr(ccxt_async, exchange_id, None)
    if exchange_cls is None:
        raise MarketIsolationError(f"Unsupported ccxt exchange_id: '{exchange_id}'.")

    try:
        options = build_ccxt_client_options(exchange_id)
    except UnknownVenueDriverError:
        options = {"defaultType": "swap"}
    options["adjustForTimeDifference"] = True
    options["recvWindow"] = 10_000

    params: dict[str, object] = {
        "enableRateLimit": True,
        "timeout": timeout_ms,
        "options": options,
    }
    if api_key is not None:
        params["apiKey"] = api_key
    if secret is not None:
        params["secret"] = secret
    if password is not None:
        params["password"] = password

    client = exchange_cls(params)
    if demo_trading or (sandbox and exchange_id.lower() == "binanceusdm"):
        if hasattr(client, "enable_demo_trading"):
            client.enable_demo_trading(True)
        else:
            client.set_sandbox_mode(True)
    elif sandbox:
        client.set_sandbox_mode(True)
    return cast(CCXTFuturesClientProtocol, client)