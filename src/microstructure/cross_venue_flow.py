from collections import deque
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_SAMPLED_LIQ_VENUES = frozenset({"binanceusdm", "okx"})
_BANKRUPTCY_PRICE_VENUES = frozenset({"bybit", "okx"})


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


def _quarter_hour_boundary(ts: datetime) -> datetime:
    utc_ts = ts.astimezone(UTC)
    minute = (utc_ts.minute // 15) * 15
    return utc_ts.replace(minute=minute, second=0, microsecond=0)


class VenueTradeEvent(BaseModel):
    """Normalized trade event tagged with exchange venue and optional ctVal scaling."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str = Field(..., min_length=2)
    symbol: str = Field(..., min_length=3)
    timestamp: datetime
    price: Decimal = Field(..., gt=Decimal(0))
    quantity: Decimal = Field(..., gt=Decimal(0))
    contract_size: Decimal = Field(default=Decimal(1), gt=Decimal(0))
    aggressor_side: Literal["BUY", "SELL"]

    @field_validator("timestamp")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "VenueTradeEvent.timestamp")

    @property
    def base_quantity(self) -> Decimal:
        return self.quantity * self.contract_size

    @property
    def notional_usdt(self) -> Decimal:
        return self.price * self.base_quantity


class CrossVenueFlowConfig(BaseModel):
    """Window and staleness configuration for cross-exchange order-flow aggregation."""

    model_config = ConfigDict(frozen=True)

    rolling_window_seconds: int = Field(default=300, ge=10)
    venue_stale_seconds: int = Field(default=30, ge=5)
    min_active_venues: int = Field(default=2, ge=1)


class CrossVenueFlowSnapshot(BaseModel):
    """Aggregated cross-venue taker order flow (excluding stale/disconnected venues)."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    as_of_utc: datetime
    active_venues: tuple[str, ...]
    stale_venues: tuple[str, ...]
    total_buy_notional_usdt: Decimal
    total_sell_notional_usdt: Decimal
    world_delta_usdt: Decimal
    world_delta_norm: Decimal = Field(..., ge=Decimal(-1), le=Decimal(1))
    venue_deltas_norm: dict[str, Decimal]
    venue_agreement_ratio: Decimal = Field(..., ge=Decimal(0), le=Decimal(1))
    dominant_venue: str | None = None


class CrossVenueFlowAggregator:
    """Tracks rolling taker flow across multiple perpetual exchanges with stale guards."""

    def __init__(self, symbol: str, config: CrossVenueFlowConfig | None = None) -> None:
        self._symbol = symbol
        self._config = config or CrossVenueFlowConfig()
        self._trades: dict[str, deque[tuple[datetime, Decimal, Literal["BUY", "SELL"]]]] = {}
        self._last_seen: dict[str, datetime] = {}

    def on_trade(self, event: VenueTradeEvent) -> None:
        if event.symbol != self._symbol:
            raise ValueError(f"Symbol mismatch: expected '{self._symbol}', got '{event.symbol}'.")
        venue = event.exchange_id.strip().lower()
        buf = self._trades.setdefault(venue, deque())
        buf.append((event.timestamp, event.notional_usdt, event.aggressor_side))
        prev_seen = self._last_seen.get(venue)
        self._last_seen[venue] = (
            event.timestamp if prev_seen is None else max(prev_seen, event.timestamp)
        )

    def _prune(self, venue: str, as_of_utc: datetime) -> None:
        buf = self._trades.get(venue)
        if not buf:
            return
        cutoff = as_of_utc.timestamp() - float(self._config.rolling_window_seconds)
        while buf and buf[0][0].timestamp() < cutoff:
            buf.popleft()

    def snapshot(self, as_of_utc: datetime) -> CrossVenueFlowSnapshot:
        utc_now = _ensure_utc(as_of_utc, "as_of_utc")
        active: list[str] = []
        stale: list[str] = []
        venue_deltas: dict[str, Decimal] = {}
        venue_volumes: dict[str, Decimal] = {}
        total_buy = Decimal(0)
        total_sell = Decimal(0)

        for venue in sorted(self._trades.keys()):
            self._prune(venue, utc_now)
            last_ts = self._last_seen.get(venue)
            if (
                last_ts is None
                or (utc_now - last_ts).total_seconds() > float(self._config.venue_stale_seconds)
            ):
                stale.append(venue)
                continue

            v_buy = Decimal(0)
            v_sell = Decimal(0)
            for _ts, notional, side in self._trades[venue]:
                if side == "BUY":
                    v_buy += notional
                else:
                    v_sell += notional

            v_total = v_buy + v_sell
            if v_total <= Decimal(0):
                stale.append(venue)
                continue

            active.append(venue)
            total_buy += v_buy
            total_sell += v_sell
            venue_volumes[venue] = v_total
            venue_deltas[venue] = min(
                Decimal(1),
                max(Decimal(-1), (v_buy - v_sell) / v_total),
            )

        grand_total = total_buy + total_sell
        world_delta = total_buy - total_sell
        world_norm = (
            min(Decimal(1), max(Decimal(-1), world_delta / grand_total))
            if grand_total > Decimal(0)
            else Decimal(0)
        )

        agreement = Decimal(0)
        if active and world_norm != Decimal(0):
            same_sign = sum(
                1 for v in active if (venue_deltas[v] > Decimal(0)) == (world_norm > Decimal(0))
            )
            agreement = Decimal(same_sign) / Decimal(len(active))

        dominant = (
            max(venue_volumes.keys(), key=venue_volumes.__getitem__)
            if venue_volumes
            else None
        )
        return CrossVenueFlowSnapshot(
            symbol=self._symbol,
            as_of_utc=utc_now,
            active_venues=tuple(active),
            stale_venues=tuple(stale),
            total_buy_notional_usdt=total_buy,
            total_sell_notional_usdt=total_sell,
            world_delta_usdt=world_delta,
            world_delta_norm=world_norm,
            venue_deltas_norm=venue_deltas,
            venue_agreement_ratio=agreement,
            dominant_venue=dominant,
        )


class QuarterHourSignal(BaseModel):
    """Causal 15m opening order-imbalance signal (4-12h predictive horizon)."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    bucket_start_utc: datetime
    buy_notional_usdt: Decimal
    sell_notional_usdt: Decimal
    total_notional_usdt: Decimal
    imbalance_norm: Decimal = Field(..., ge=Decimal(-1), le=Decimal(1))
    venue_count: int = Field(..., ge=0)
    horizon_bias: Literal["BULLISH", "BEARISH", "NEUTRAL"]


class QuarterHourImbalanceTracker:
    """Captures opening flow imbalance at :00/:15/:30/:45 UTC clock boundaries."""

    def __init__(
        self,
        symbol: str,
        *,
        opening_window_seconds: int = 60,
        bias_threshold: Decimal = Decimal("0.20"),
    ) -> None:
        if opening_window_seconds < 1 or opening_window_seconds >= 900:
            raise ValueError("opening_window_seconds must be within [1, 899].")
        if bias_threshold <= Decimal(0) or bias_threshold >= Decimal(1):
            raise ValueError("bias_threshold must be within (0, 1).")
        self._symbol = symbol
        self._window_s = float(opening_window_seconds)
        self._bias_threshold = bias_threshold
        self._current_bucket: datetime | None = None
        self._buy = Decimal(0)
        self._sell = Decimal(0)
        self._venues: set[str] = set()
        self._last_signal: QuarterHourSignal | None = None

    @property
    def last_signal(self) -> QuarterHourSignal | None:
        return self._last_signal

    def _finalize_current(self) -> QuarterHourSignal:
        assert self._current_bucket is not None
        total = self._buy + self._sell
        imb = (
            min(Decimal(1), max(Decimal(-1), (self._buy - self._sell) / total))
            if total > Decimal(0)
            else Decimal(0)
        )
        if imb >= self._bias_threshold:
            bias: Literal["BULLISH", "BEARISH", "NEUTRAL"] = "BULLISH"
        elif imb <= -self._bias_threshold:
            bias = "BEARISH"
        else:
            bias = "NEUTRAL"

        sig = QuarterHourSignal(
            symbol=self._symbol,
            bucket_start_utc=self._current_bucket,
            buy_notional_usdt=self._buy,
            sell_notional_usdt=self._sell,
            total_notional_usdt=total,
            imbalance_norm=imb,
            venue_count=len(self._venues),
            horizon_bias=bias,
        )
        self._last_signal = sig
        return sig

    def on_trade(self, event: VenueTradeEvent) -> QuarterHourSignal | None:
        """Process one trade; emits finalized signal when crossing to a new 15m boundary."""
        if event.symbol != self._symbol:
            raise ValueError(f"Symbol mismatch: expected '{self._symbol}', got '{event.symbol}'.")

        bucket = _quarter_hour_boundary(event.timestamp)
        emitted: QuarterHourSignal | None = None

        if self._current_bucket is None:
            self._current_bucket = bucket
        elif bucket > self._current_bucket:
            emitted = self._finalize_current()
            self._current_bucket = bucket
            self._buy = Decimal(0)
            self._sell = Decimal(0)
            self._venues.clear()
        elif bucket < self._current_bucket:
            return None

        elapsed = (event.timestamp - bucket).total_seconds()
        if 0.0 <= elapsed < self._window_s:
            if event.aggressor_side == "BUY":
                self._buy += event.notional_usdt
            else:
                self._sell += event.notional_usdt
            self._venues.add(event.exchange_id.strip().lower())

        return emitted


class LiquidationEvent(BaseModel):
    """Normalized liquidation event preserving both event_time and received_time."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str = Field(..., min_length=2)
    symbol: str = Field(..., min_length=3)
    event_time_utc: datetime
    received_time_utc: datetime
    liquidated_side: Literal["LONG", "SHORT"]
    price: Decimal = Field(..., gt=Decimal(0))
    quantity: Decimal = Field(..., gt=Decimal(0))
    contract_size: Decimal = Field(default=Decimal(1), gt=Decimal(0))

    @field_validator("event_time_utc", "received_time_utc")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "liquidation_timestamp")

    @property
    def notional_usdt(self) -> Decimal:
        return self.price * self.quantity * self.contract_size


class LiquidationBurstSnapshot(BaseModel):
    """Sanitized burst warning (lower-bound only due to exchange sampling limits)."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    as_of_utc: datetime
    long_liquidated_usdt: Decimal
    short_liquidated_usdt: Decimal
    total_liquidated_usdt: Decimal
    late_events_dropped: int = Field(..., ge=0)
    sampled_lower_bound_only: bool = True
    contains_bankruptcy_prices: bool
    burst_alert: bool
    dominant_side: Literal["LONG", "SHORT", "NONE"]


class SanitizedLiquidationMonitor:
    """Filters delayed liquidation events and flags forced-deleveraging bursts safely."""

    def __init__(
        self,
        symbol: str,
        *,
        max_event_delay_seconds: int = 30,
        burst_window_seconds: int = 60,
        burst_threshold_usdt: Decimal = Decimal(500_000),
    ) -> None:
        if max_event_delay_seconds < 1 or burst_window_seconds < 1:
            raise ValueError("Delay and burst window thresholds must be >= 1.")
        if burst_threshold_usdt <= Decimal(0):
            raise ValueError("burst_threshold_usdt must be > 0.")
        self._symbol = symbol
        self._max_delay_s = float(max_event_delay_seconds)
        self._window_s = float(burst_window_seconds)
        self._threshold = burst_threshold_usdt
        self._events: deque[tuple[datetime, Literal["LONG", "SHORT"], Decimal, str]] = deque()
        self._late_dropped = 0

    def on_liquidation(self, event: LiquidationEvent) -> bool:
        """Accept fresh liquidation event; return False and count if delayed (e.g. OKX lag)."""
        if event.symbol != self._symbol:
            raise ValueError(f"Symbol mismatch: expected '{self._symbol}', got '{event.symbol}'.")
        delay_s = (event.received_time_utc - event.event_time_utc).total_seconds()
        if delay_s > self._max_delay_s or delay_s < -5.0:
            self._late_dropped += 1
            return False
        venue = event.exchange_id.strip().lower()
        self._events.append((event.event_time_utc, event.liquidated_side, event.notional_usdt, venue))
        return True

    def snapshot(self, as_of_utc: datetime) -> LiquidationBurstSnapshot:
        utc_now = _ensure_utc(as_of_utc, "as_of_utc")
        cutoff = utc_now.timestamp() - self._window_s
        while self._events and self._events[0][0].timestamp() < cutoff:
            self._events.popleft()

        long_liq = Decimal(0)
        short_liq = Decimal(0)
        has_sampled = False
        has_bankruptcy = False

        for _ts, side, notional, venue in self._events:
            if side == "LONG":
                long_liq += notional
            else:
                short_liq += notional
            if venue in _SAMPLED_LIQ_VENUES:
                has_sampled = True
            if venue in _BANKRUPTCY_PRICE_VENUES:
                has_bankruptcy = True

        total = long_liq + short_liq
        if long_liq > short_liq:
            dominant: Literal["LONG", "SHORT", "NONE"] = "LONG"
        elif short_liq > long_liq:
            dominant = "SHORT"
        else:
            dominant = "NONE"

        return LiquidationBurstSnapshot(
            symbol=self._symbol,
            as_of_utc=utc_now,
            long_liquidated_usdt=long_liq,
            short_liquidated_usdt=short_liq,
            total_liquidated_usdt=total,
            late_events_dropped=self._late_dropped,
            sampled_lower_bound_only=has_sampled or bool(self._events),
            contains_bankruptcy_prices=has_bankruptcy,
            burst_alert=total >= self._threshold,
            dominant_side=dominant,
        )