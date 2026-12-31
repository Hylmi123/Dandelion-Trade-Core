import asyncio
import json
import logging
import math
import urllib.request
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from urllib.error import URLError

from pydantic import BaseModel, ConfigDict, Field

from src.adapters.ccxt_futures import create_ccxt_futures_client
from src.adapters.futures_models import CCXTFuturesClientProtocol
from src.fundamentals.macro_sentiment import (
    MacroEventCalendar,
    MacroEventSpec,
    MacroEventType,
    SentimentBucket,
    classify_sentiment_bucket,
)
from src.regime.mtf_regime import MarketRegime

logger = logging.getLogger(__name__)

ClockFn = Callable[[], datetime]
PublicOhlcvFetcherFn = Callable[[str, str, str, int], Awaitable[Sequence[Sequence[object]]]]
PublicSymbolsFetcherFn = Callable[[str], Awaitable[Sequence[str]]]
PublicFgiFetcherFn = Callable[[], Awaitable[int | None]]

ALLOWED_CHART_EXCHANGES: tuple[str, ...] = (
    "binanceusdm",
    "bybit",
    "okx",
    "krakenfutures",
    "coinbaseinternational",
)
ALLOWED_CHART_TIMEFRAMES: tuple[str, ...] = ("5m", "15m", "1h", "4h")
ALLOWED_CHART_SYMBOLS: tuple[str, ...] = (
    "BTC/USDT:USDT",
    "ETH/USDT:USDT",
    "SOL/USDT:USDT",
)
_EXCHANGE_SET = frozenset(ALLOWED_CHART_EXCHANGES)
_TIMEFRAME_SET = frozenset(ALLOWED_CHART_TIMEFRAMES)
_DEFAULT_CACHE_TTL_SECONDS = 10.0
_DEFAULT_SYMBOLS_TTL_SECONDS = 300.0
_DEFAULT_FGI_TTL_SECONDS = 900.0


def _utc_now() -> datetime:
    return datetime.now(tz=UTC)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _to_finite_float(raw: object) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float, Decimal)):
        val = float(raw)
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            val = float(stripped)
        except ValueError:
            return None
    else:
        return None
    return val if math.isfinite(val) else None


class MarketCandlePoint(BaseModel):
    """Lightweight validated OHLCV point serialized to the local Canvas chart."""

    model_config = ConfigDict(frozen=True)

    timestamp_ms: int = Field(..., ge=0)
    open: float = Field(..., gt=0.0)
    high: float = Field(..., gt=0.0)
    low: float = Field(..., gt=0.0)
    close: float = Field(..., gt=0.0)
    volume: float = Field(..., ge=0.0)


class MarketCandlesResponse(BaseModel):
    """Public cached candle response returned by GET /api/market/candles."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    exchange_id: str
    timeframe: str
    cached: bool
    source: str
    updated_at_utc: str
    candles: tuple[MarketCandlePoint, ...]
    error: str | None = None


class MarketSymbolsResponse(BaseModel):
    """Public cached linear swap symbols returned by GET /api/market/symbols."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str
    cached: bool
    symbols: tuple[str, ...]
    error: str | None = None


class ChartOverlayLevels(BaseModel):
    """Optional price overlay lines drawn over the candlestick canvas."""

    model_config = ConfigDict(frozen=True)

    entry_price: Decimal | None = None
    tp_price: Decimal | None = None
    sl_price: Decimal | None = None
    mark_price: Decimal | None = None


class ResponsibleHudSnapshot(BaseModel):
    """Computed state for the Responsible Trader HUD cards."""

    model_config = ConfigDict(frozen=True)

    fgi_value: int | None = Field(default=None, ge=0, le=100)
    sentiment_bucket: SentimentBucket
    regime: MarketRegime
    advice_id: str
    advice_en: str
    daily_drawdown_pct: Decimal = Field(..., ge=Decimal(0))
    max_daily_drawdown_pct: Decimal = Field(..., gt=Decimal(0))
    drawdown_ratio_pct: Decimal = Field(..., ge=Decimal(0), le=Decimal(100))
    next_event_label: str | None = None
    next_event_utc: datetime | None = None
    seconds_to_next_event: int | None = None
    macro_window_active: bool = False


def normalize_chart_symbol(raw_symbol: str) -> str:
    """Normalize flexible token input (e.g. 'pepe', 'SUIUSDT') to 'BASE/USDT:USDT'."""
    cleaned = raw_symbol.strip().upper().replace("_", "/").replace("-", "/")
    if not cleaned:
        raise ValueError("Symbol cannot be empty.")

    if ":" in cleaned:
        pair_part, settle_part = cleaned.split(":", maxsplit=1)
        if settle_part != "USDT":
            raise ValueError(
                f"Only USDT-margined perpetual swaps are allowed, got '{raw_symbol}'."
            )
        if "/" in pair_part:
            base_part, quote_part = pair_part.split("/", maxsplit=1)
            if not base_part or quote_part != "USDT":
                raise ValueError(
                    f"Only USDT-margined perpetual swaps are allowed, got '{raw_symbol}'."
                )
            return f"{base_part}/USDT:USDT"
        base = pair_part[:-4] if pair_part.endswith("USDT") and len(pair_part) > 4 else pair_part
        if not base:
            raise ValueError(f"Invalid symbol '{raw_symbol}'.")
        return f"{base}/USDT:USDT"

    if "/" in cleaned:
        base_part, quote_part = cleaned.split("/", maxsplit=1)
        if not base_part or quote_part != "USDT":
            raise ValueError(
                f"Only USDT-margined perpetual swaps are allowed, got '{raw_symbol}'."
            )
        return f"{base_part}/USDT:USDT"

    base = cleaned[:-4] if cleaned.endswith("USDT") and len(cleaned) > 4 else cleaned
    return f"{base}/USDT:USDT"


def validate_chart_query(
    *,
    symbol: str,
    exchange_id: str,
    timeframe: str,
    limit: int,
) -> tuple[str, str, str, int]:
    """Enforce CEX linear perpetual symbol, supported venue, timeframe, and limit."""
    norm_symbol = symbol.strip().upper()
    norm_exch = exchange_id.strip().lower()
    norm_tf = timeframe.strip()

    if "/" not in norm_symbol or ":" not in norm_symbol:
        raise ValueError(
            "Symbol must use linear perpetual format 'BASE/QUOTE:USDT' (e.g. BTC/USDT:USDT)."
        )
    settle = norm_symbol.split(":", maxsplit=1)[1]
    if settle != "USDT":
        raise ValueError(f"Only USDT-margined perpetual swaps are allowed, got '{norm_symbol}'.")
    if norm_exch not in _EXCHANGE_SET:
        allowed = ", ".join(ALLOWED_CHART_EXCHANGES)
        raise ValueError(f"Unsupported exchange_id '{exchange_id}'. Allowed: {allowed}.")
    if norm_tf not in _TIMEFRAME_SET:
        allowed_tf = ", ".join(ALLOWED_CHART_TIMEFRAMES)
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Allowed: {allowed_tf}.")
    clamped_limit = max(20, min(200, limit))
    return norm_symbol, norm_exch, norm_tf, clamped_limit


async def _default_public_ohlcv_fetcher(
    exchange_id: str,
    symbol: str,
    timeframe: str,
    limit: int,
) -> Sequence[Sequence[object]]:
    """Fetch public OHLCV candles via CCXT with zero API keys."""
    client: CCXTFuturesClientProtocol | None = None
    try:
        client = create_ccxt_futures_client(exchange_id)
        return await client.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception as close_exc:
                logger.warning(
                    "Failed closing public CCXT candle client: %s",
                    type(close_exc).__name__,
                )


async def _default_public_symbols_fetcher(exchange_id: str) -> tuple[str, ...]:
    """Fetch all active linear USDT perpetual symbols from a venue without API keys."""
    client: CCXTFuturesClientProtocol | None = None
    try:
        client = create_ccxt_futures_client(exchange_id)
        raw_markets = await client.load_markets()
        if not isinstance(raw_markets, Mapping):
            return ()
        symbols: list[str] = []
        for sym, info in raw_markets.items():
            if not isinstance(info, Mapping):
                continue
            if not info.get("linear") or not info.get("swap"):
                continue
            if info.get("active") is False:
                continue
            settle = str(info.get("settle") or "").upper()
            if settle != "USDT":
                continue
            symbols.append(str(sym).upper())
        return tuple(sorted(set(symbols)))
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception as close_exc:
                logger.warning(
                    "Failed closing public CCXT symbols client: %s",
                    type(close_exc).__name__,
                )


def _fetch_fgi_sync() -> int | None:
    req = urllib.request.Request(
        "https://api.alternative.me/fng/?limit=1",
        headers={"User-Agent": "dandelion-trade-core/2.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            payload = json.loads(resp.read(4096).decode("utf-8", errors="ignore"))
        rows = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(rows, list) and rows:
            raw_val = rows[0].get("value") if isinstance(rows[0], dict) else None
            if raw_val is not None:
                return max(0, min(100, int(str(raw_val).strip())))
    except (URLError, TimeoutError, OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.warning("Public FGI fetch unavailable: %s", type(exc).__name__)
    return None


async def _default_public_fgi_fetcher() -> int | None:
    return await asyncio.to_thread(_fetch_fgi_sync)


def estimate_regime_from_candles(candles: Sequence[MarketCandlePoint]) -> MarketRegime:
    """Deterministically classify MarketRegime from recent OHLCV bars for HUD display."""
    if len(candles) < 24:
        return MarketRegime.WARMUP

    window = candles[-21:]
    closes = [c.close for c in window]
    path_sum = sum(abs(closes[idx] - closes[idx - 1]) for idx in range(1, len(closes)))
    net_move = abs(closes[-1] - closes[0])
    ker = 0.0 if path_sum <= 0.0 else min(1.0, net_move / path_sum)

    ranges = [(c.high - c.low) / c.close for c in candles[-20:]]
    avg_range = sum(ranges) / len(ranges)
    recent_range = sum(ranges[-5:]) / 5.0
    last_range = ranges[-1]

    if avg_range > 0.0 and last_range >= avg_range * 3.0:
        return MarketRegime.STRESS_CROWDED
    if avg_range > 0.0 and recent_range <= avg_range * 0.55 and ker < 0.25:
        return MarketRegime.VOL_SQUEEZE
    if ker >= 0.30:
        return MarketRegime.TREND_UP if closes[-1] >= closes[0] else MarketRegime.TREND_DOWN
    return MarketRegime.RANGE_SIDEWAYS


def _parse_ohlcv_rows(raw_rows: Sequence[Sequence[object]]) -> tuple[MarketCandlePoint, ...]:
    by_ts: dict[int, MarketCandlePoint] = {}
    for row in raw_rows:
        if len(row) < 6:
            continue
        ts_f = _to_finite_float(row[0])
        open_f = _to_finite_float(row[1])
        high_f = _to_finite_float(row[2])
        low_f = _to_finite_float(row[3])
        close_f = _to_finite_float(row[4])
        vol_f = _to_finite_float(row[5])
        if (
            ts_f is None
            or open_f is None
            or high_f is None
            or low_f is None
            or close_f is None
            or vol_f is None
        ):
            continue
        if ts_f < 0 or min(open_f, high_f, low_f, close_f) <= 0.0 or vol_f < 0.0:
            continue
        if high_f < max(open_f, close_f, low_f) or low_f > min(open_f, close_f, high_f):
            continue
        ts_ms = int(ts_f)
        by_ts[ts_ms] = MarketCandlePoint(
            timestamp_ms=ts_ms,
            open=open_f,
            high=high_f,
            low=low_f,
            close=close_f,
            volume=vol_f,
        )
    return tuple(by_ts[ts] for ts in sorted(by_ts))


class PublicMarketDataCache:
    """In-memory TTL cache serving public CCXT candles, symbols, and FGI without API keys."""

    def __init__(
        self,
        *,
        ttl_seconds: float = _DEFAULT_CACHE_TTL_SECONDS,
        symbols_ttl_seconds: float = _DEFAULT_SYMBOLS_TTL_SECONDS,
        fgi_ttl_seconds: float = _DEFAULT_FGI_TTL_SECONDS,
        fetcher: PublicOhlcvFetcherFn | None = None,
        symbols_fetcher: PublicSymbolsFetcherFn | None = None,
        fgi_fetcher: PublicFgiFetcherFn | None = None,
        clock: ClockFn | None = None,
    ) -> None:
        if ttl_seconds <= 0.0:
            raise ValueError("ttl_seconds must be > 0.")
        if symbols_ttl_seconds <= 0.0:
            raise ValueError("symbols_ttl_seconds must be > 0.")
        if fgi_ttl_seconds <= 0.0:
            raise ValueError("fgi_ttl_seconds must be > 0.")
        self._ttl_seconds = ttl_seconds
        self._symbols_ttl_seconds = symbols_ttl_seconds
        self._fgi_ttl_seconds = fgi_ttl_seconds
        self._fetcher: PublicOhlcvFetcherFn = fetcher or _default_public_ohlcv_fetcher
        self._symbols_fetcher: PublicSymbolsFetcherFn = (
            symbols_fetcher or _default_public_symbols_fetcher
        )
        self._fgi_fetcher: PublicFgiFetcherFn = fgi_fetcher or _default_public_fgi_fetcher
        self._clock: ClockFn = clock or _utc_now
        self._cache: dict[tuple[str, str, str, int], tuple[datetime, MarketCandlesResponse]] = {}
        self._symbols_cache: dict[str, tuple[datetime, MarketSymbolsResponse]] = {}
        self._fgi_cache: tuple[datetime, int | None] | None = None

    def _resolve_cached_symbol_alias(self, exchange_id: str, norm_symbol: str) -> str:
        cached = self._symbols_cache.get(exchange_id)
        if cached is None:
            return norm_symbol
        syms = cached[1].symbols
        if not syms or norm_symbol in syms:
            return norm_symbol
        base = norm_symbol.split("/", maxsplit=1)[0]
        for mult in ("1000", "10000", "1M"):
            candidate = f"{mult}{base}/USDT:USDT"
            if candidate in syms:
                return candidate
        return norm_symbol

    async def get_fgi_value(self) -> int | None:
        now_utc = _ensure_utc(self._clock())
        if self._fgi_cache is not None:
            cached_at, cached_val = self._fgi_cache
            if (now_utc - cached_at).total_seconds() < self._fgi_ttl_seconds:
                return cached_val
        val = await self._fgi_fetcher()
        if val is not None or self._fgi_cache is None:
            self._fgi_cache = (now_utc, val)
            return val
        return self._fgi_cache[1]

    async def get_symbols(self, *, exchange_id: str = "binanceusdm") -> MarketSymbolsResponse:
        norm_exch = exchange_id.strip().lower()
        if norm_exch not in _EXCHANGE_SET:
            allowed = ", ".join(ALLOWED_CHART_EXCHANGES)
            raise ValueError(f"Unsupported exchange_id '{exchange_id}'. Allowed: {allowed}.")

        now_utc = _ensure_utc(self._clock())
        cached_entry = self._symbols_cache.get(norm_exch)
        if cached_entry is not None:
            cached_at, payload = cached_entry
            if (now_utc - cached_at).total_seconds() < self._symbols_ttl_seconds:
                return payload.model_copy(update={"cached": True})

        try:
            raw_syms = await self._symbols_fetcher(norm_exch)
            clean_syms = tuple(sorted({s.strip().upper() for s in raw_syms if s.strip()}))
            resp = MarketSymbolsResponse(
                exchange_id=norm_exch,
                cached=False,
                symbols=clean_syms or ALLOWED_CHART_SYMBOLS,
            )
            self._symbols_cache[norm_exch] = (now_utc, resp)
            return resp
        except Exception as exc:
            exc_name = type(exc).__name__
            logger.warning("Public symbols fetch failed [exch=%s]: %s", norm_exch, exc_name)
            if cached_entry is not None:
                return cached_entry[1].model_copy(update={"cached": True, "error": exc_name})
            return MarketSymbolsResponse(
                exchange_id=norm_exch,
                cached=False,
                symbols=ALLOWED_CHART_SYMBOLS,
                error=f"Gagal memuat daftar token ({exc_name}).",
            )

    async def get_candles(
        self,
        *,
        symbol: str = "BTC/USDT:USDT",
        exchange_id: str = "binanceusdm",
        timeframe: str = "15m",
        limit: int = 80,
    ) -> MarketCandlesResponse:
        norm_sym, norm_exch, norm_tf, clamped_limit = validate_chart_query(
            symbol=symbol,
            exchange_id=exchange_id,
            timeframe=timeframe,
            limit=limit,
        )
        resolved_sym = self._resolve_cached_symbol_alias(norm_exch, norm_sym)
        key = (norm_exch, resolved_sym, norm_tf, clamped_limit)
        now_utc = _ensure_utc(self._clock())

        cached_entry = self._cache.get(key)
        if cached_entry is not None:
            cached_at, payload = cached_entry
            if (now_utc - cached_at).total_seconds() < self._ttl_seconds:
                return payload.model_copy(update={"cached": True})

        try:
            raw_rows = await self._fetcher(norm_exch, resolved_sym, norm_tf, clamped_limit)
            parsed = _parse_ohlcv_rows(raw_rows)
            resp = MarketCandlesResponse(
                symbol=resolved_sym,
                exchange_id=norm_exch,
                timeframe=norm_tf,
                cached=False,
                source="public_ccxt",
                updated_at_utc=now_utc.isoformat(),
                candles=parsed,
            )
            self._cache[key] = (now_utc, resp)
            return resp
        except Exception as exc:
            exc_name = type(exc).__name__
            logger.warning(
                "Public candle fetch failed [exch=%s, sym=%s, tf=%s]: %s",
                norm_exch,
                resolved_sym,
                norm_tf,
                exc_name,
            )
            if cached_entry is not None:
                return cached_entry[1].model_copy(
                    update={"cached": True, "source": "stale_cache", "error": exc_name}
                )
            if exc_name in ("ExchangeNotAvailable", "RequestTimeout", "NetworkError"):
                err_msg = (
                    f"Koneksi ke {norm_exch} gagal/diblokir ({exc_name}). "
                    "Ganti bursa di dropdown (mis. okx/bybit/krakenfutures) atau gunakan DoH/VPN."
                )
            else:
                err_msg = f"Gagal memuat candle publik ({exc_name})."
            return MarketCandlesResponse(
                symbol=resolved_sym,
                exchange_id=norm_exch,
                timeframe=norm_tf,
                cached=False,
                source="unavailable",
                updated_at_utc=now_utc.isoformat(),
                candles=(),
                error=err_msg,
            )


def _regime_sentiment_advice(
    bucket: SentimentBucket,
    regime: MarketRegime,
) -> tuple[str, str]:
    """Deterministic advice pairing Fear & Greed bucket with MTFRegime."""
    if regime == MarketRegime.STRESS_CROWDED:
        return (
            "Volatilitas/funding ekstrem: hentikan entry baru & perketat Stop-Loss.",
            "Extreme volatility/funding: pause new entries & tighten Stop-Loss.",
        )
    if regime == MarketRegime.TREND_UP and bucket in (
        SentimentBucket.EXTREME_FEAR,
        SentimentBucket.FEAR,
    ):
        return (
            "Trend naik di tengah rasa takut (wall of worry): ikuti disiplin setup.",
            "Uptrend amid fear (wall of worry): stay disciplined with rules.",
        )
    if regime == MarketRegime.TREND_UP and bucket == SentimentBucket.EXTREME_GREED:
        return (
            "Eforia tinggi: hindari FOMO, turunkan ukuran risiko & jaga trailing SL.",
            "Extreme greed: avoid FOMO, reduce sizing & tighten trailing SL.",
        )
    if regime == MarketRegime.TREND_DOWN and bucket == SentimentBucket.EXTREME_FEAR:
        return (
            "Trend turun + panik: jangan tangkap pisau jatuh; ikuti aturan short.",
            "Downtrend + panic: avoid catching falling knives; respect rules.",
        )
    if regime == MarketRegime.RANGE_SIDEWAYS and bucket == SentimentBucket.EXTREME_FEAR:
        return (
            "Pasar sideways & panik: kurangi aktivitas untuk hindari whipsaw/fee.",
            "Sideways + fear: stay patient to avoid whipsaw & fee bleed.",
        )
    if regime == MarketRegime.VOL_SQUEEZE:
        return (
            "Kompresi volatilitas: tunggu konfirmasi arah & jaga ukuran posisi.",
            "Volatility squeeze: wait for confirmed direction & keep sizing light.",
        )
    if bucket == SentimentBucket.UNAVAILABLE:
        return (
            "Data Fear & Greed belum tersedia; fokus pada aturan risiko & rezim.",
            "Fear & Greed feed unavailable; focus on risk caps & regime state.",
        )
    return (
        "Sentimen & rezim seimbang: jalankan rencana sesuai batas risiko harian.",
        "Balanced sentiment & regime: stick to daily risk limits.",
    )


def _find_next_macro_event(
    calendar: MacroEventCalendar | None,
    now_utc: datetime,
) -> tuple[str | None, datetime | None, int | None, bool]:
    if calendar is None:
        return None, None, None, False
    state = calendar.evaluate(now_utc)
    if state.in_active_window:
        active_id = state.active_event_ids[0] if state.active_event_ids else "EVENT"
        matched = next((e for e in calendar.events if e.event_id == active_id), None)
        label = matched.event_type.value if matched is not None else active_id
        ev_utc = matched.scheduled_utc if matched is not None else now_utc
        secs = max(0, int((ev_utc - now_utc).total_seconds()))
        return label, ev_utc, secs, True

    upcoming: MacroEventSpec | None = None
    for ev in calendar.events:
        if ev.event_type == MacroEventType.HALVING_EPOCH:
            continue
        if ev.scheduled_utc > now_utc:
            upcoming = ev
            break
    if upcoming is None:
        return None, None, None, False
    secs = max(0, int((upcoming.scheduled_utc - now_utc).total_seconds()))
    return upcoming.event_type.value, upcoming.scheduled_utc, secs, False


def compute_hud_snapshot(
    *,
    now_utc: datetime,
    fgi_value: int | None,
    regime: MarketRegime,
    daily_drawdown_pct: Decimal,
    max_daily_drawdown_pct: Decimal,
    macro_calendar: MacroEventCalendar | None = None,
) -> ResponsibleHudSnapshot:
    """Compute deterministic Responsible Trader HUD snapshot."""
    utc_now = _ensure_utc(now_utc)
    clamped_fgi = None if fgi_value is None else max(0, min(100, fgi_value))
    bucket = classify_sentiment_bucket(
        None if clamped_fgi is None else Decimal(clamped_fgi)
    )
    advice_id, advice_en = _regime_sentiment_advice(bucket, regime)

    safe_dd = max(Decimal(0), daily_drawdown_pct)
    safe_cap = max(Decimal("0.01"), max_daily_drawdown_pct)
    ratio = min(
        Decimal(100),
        (safe_dd / safe_cap * Decimal(100)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP),
    )
    ev_label, ev_utc, ev_secs, active = _find_next_macro_event(macro_calendar, utc_now)
    return ResponsibleHudSnapshot(
        fgi_value=clamped_fgi,
        sentiment_bucket=bucket,
        regime=regime,
        advice_id=advice_id,
        advice_en=advice_en,
        daily_drawdown_pct=safe_dd,
        max_daily_drawdown_pct=safe_cap,
        drawdown_ratio_pct=ratio,
        next_event_label=ev_label,
        next_event_utc=ev_utc,
        seconds_to_next_event=ev_secs,
        macro_window_active=active,
    )


def _bucket_color(bucket: SentimentBucket) -> str:
    return {
        SentimentBucket.EXTREME_FEAR: "#ef4444",
        SentimentBucket.FEAR: "#f97316",
        SentimentBucket.NEUTRAL: "#eab308",
        SentimentBucket.GREED: "#84cc16",
        SentimentBucket.EXTREME_GREED: "#22c55e",
        SentimentBucket.UNAVAILABLE: "#64748b",
    }[bucket]


def render_fgi_gauge_svg(fgi_value: int | None, bucket: SentimentBucket) -> str:
    """Render zero-dependency CSP-safe semi-circle SVG Fear & Greed gauge."""
    val_for_angle = 50 if fgi_value is None else max(0, min(100, fgi_value))
    angle_rad = math.radians(180.0 - (val_for_angle / 100.0) * 180.0)
    cx, cy, r_needle = 100.0, 92.0, 62.0
    nx = cx + r_needle * math.cos(angle_rad)
    ny = cy - r_needle * math.sin(angle_rad)
    val_txt = "N/A" if fgi_value is None else str(val_for_angle)
    accent = _bucket_color(bucket)
    bucket_txt = escape(bucket.value.replace("_", " "))
    return (
        "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 200 124' "
        "width='200' height='118' role='img' style='font-family:system-ui,sans-serif' "
        f"aria-label='Fear and Greed {escape(val_txt)} {bucket_txt}'>"
        "<path d='M 24 92 A 76 76 0 0 1 56 31' fill='none' stroke='#ef4444' stroke-width='12'/>"
        "<path d='M 56 31 A 76 76 0 0 1 100 16' fill='none' stroke='#f97316' stroke-width='12'/>"
        "<path d='M 100 16 A 76 76 0 0 1 144 31' fill='none' stroke='#eab308' stroke-width='12'/>"
        "<path d='M 144 31 A 76 76 0 0 1 176 92' fill='none' stroke='#22c55e' stroke-width='12'/>"
        f"<line x1='100' y1='92' x2='{nx:.1f}' y2='{ny:.1f}' "
        "stroke='#f8fafc' stroke-width='3' stroke-linecap='round'/>"
        f"<circle cx='100' cy='92' r='5' fill='{accent}'/>"
        f"<text x='100' y='77' text-anchor='middle' fill='#f8fafc' "
        f"font-size='20' font-weight='700'>{escape(val_txt)}</text>"
        f"<text x='100' y='115' text-anchor='middle' fill='{accent}' "
        f"font-size='11' font-weight='700'>{bucket_txt}</text></svg>"
    )


def _format_countdown(seconds: int | None) -> str:
    if seconds is None:
        return "--:--:--"
    days, rem = divmod(max(0, seconds), 86_400)
    hours, rem = divmod(rem, 3_600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}:{mins:02d}:{secs:02d}"
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def _opt_float_str(val: Decimal | None) -> float | None:
    return None if val is None else float(val)


def render_market_chart_and_hud_html(
    *,
    lang: str,
    symbol: str,
    exchange_id: str,
    timeframe: str,
    overlays: ChartOverlayLevels,
    hud: ResponsibleHudSnapshot,
) -> str:
    """Render live Canvas candlestick chart card + 3-card Responsible Trader HUD."""
    is_id = lang == "id"
    sym_opts = "".join(
        f"<option value='{escape(s)}'></option>"
        for s in ALLOWED_CHART_SYMBOLS
    )
    sym_ph = "Token (mis. BTC, PEPE, SUI)" if is_id else "Token (e.g. BTC, PEPE, SUI)"
    ex_opts = "".join(
        f"<option value='{escape(e)}'{' selected' if e == exchange_id else ''}>"
        f"{escape(e)}</option>"
        for e in ALLOWED_CHART_EXCHANGES
    )
    tf_btns = "".join(
        f"<button type='button' class='btn-sm tf-btn "
        f"{'btn-ok' if tf == timeframe else 'btn-ghost'}' data-tf='{escape(tf)}'>"
        f"{escape(tf)}</button>"
        for tf in ALLOWED_CHART_TIMEFRAMES
    )
    overlay_json = json.dumps(
        {
            "entry": _opt_float_str(overlays.entry_price),
            "tp": _opt_float_str(overlays.tp_price),
            "sl": _opt_float_str(overlays.sl_price),
            "mark_price": _opt_float_str(overlays.mark_price),
        }
    ).replace("</", "<\\/")

    chart_title = (
        "Grafik Pasar Real-Time (Publik, Tanpa API Key)"
        if is_id
        else "Real-Time Market Chart (Public, No API Key)"
    )
    overlay_hint = (
        "Garis overlay: Entry (biru), TP (hijau), SL/mark_price (merah)."
        if is_id
        else "Overlay lines: Entry (blue), TP (green), SL/mark_price (red)."
    )
    refresh_lbl = "Muat Ulang" if is_id else "Refresh"
    dd_ratio = hud.drawdown_ratio_pct
    dd_cls = "danger" if dd_ratio >= Decimal(80) else ("warn" if dd_ratio >= Decimal(50) else "ok")
    dd_title = "Batas Drawdown Harian" if is_id else "Daily Drawdown Limit"
    dd_sub = (
        f"Terpakai {hud.daily_drawdown_pct:.2f}% dari batas {hud.max_daily_drawdown_pct:.2f}% "
        f"({dd_ratio:.1f}%)"
        if is_id
        else f"Used {hud.daily_drawdown_pct:.2f}% of {hud.max_daily_drawdown_pct:.2f}% limit "
        f"({dd_ratio:.1f}%)"
    )
    dd_hint = (
        "Circuit breaker memblokir entry baru saat mencapai 100%."
        if is_id
        else "Circuit breaker pauses new entries at 100%."
    )
    fgi_title = "Fear & Greed x Rezim" if is_id else "Fear & Greed x Regime"
    advice_txt = hud.advice_id if is_id else hud.advice_en
    gauge_svg = render_fgi_gauge_svg(hud.fgi_value, hud.sentiment_bucket)

    macro_title = "Rilis Data Makro (FOMC/CPI)" if is_id else "Macro Event Countdown (FOMC/CPI)"
    if hud.next_event_label is None or hud.next_event_utc is None:
        empty_macro = (
            "Belum ada jadwal FOMC/CPI dimuat." if is_id else "No FOMC/CPI schedule loaded."
        )
        macro_body = (
            "<span class='badge info'>IDLE</span>"
            f"<p class='hint' style='margin:8px 0 0'>{empty_macro}</p>"
        )
    else:
        ev_badge_cls = "danger" if hud.macro_window_active else "warn"
        ev_badge_txt = (
            ("JENDELA AKTIF" if is_id else "ACTIVE WINDOW")
            if hud.macro_window_active
            else hud.next_event_label
        )
        utc_iso = escape(hud.next_event_utc.isoformat())
        cd_txt = _format_countdown(hud.seconds_to_next_event)
        macro_note = (
            f"Jadwal UTC: {escape(hud.next_event_utc.strftime('%Y-%m-%d %H:%M'))}"
            if is_id
            else f"Scheduled UTC: {escape(hud.next_event_utc.strftime('%Y-%m-%d %H:%M'))}"
        )
        macro_body = (
            f"<span class='badge {ev_badge_cls}'>{escape(ev_badge_txt)}</span>"
            f"<div id='dtc-macro-countdown' class='countdown-val' data-event-utc='{utc_iso}'>"
            f"{escape(cd_txt)}</div>"
            f"<p class='hint' style='margin:4px 0 0'>{macro_note}</p>"
        )

    return (
        f"<script id='dtc-chart-overlay' type='application/json'>{overlay_json}</script>"
        "<div class='card'>"
        f"<div class='chart-head'><h3 style='margin:0'>{chart_title}</h3>"
        "<span id='dtc-chart-status' class='badge info'>Loading...</span></div>"
        "<div class='chart-toolbar'>"
        f"<input id='dtc-chart-symbol' list='dtc-chart-symbols-list' "
        f"value='{escape(symbol)}' placeholder='{escape(sym_ph)}' "
        "aria-label='Symbol' autocomplete='off'>"
        f"<datalist id='dtc-chart-symbols-list'>{sym_opts}</datalist>"
        f"<select id='dtc-chart-exchange' aria-label='Exchange'>{ex_opts}</select>"
        f"<div class='tf-group'>{tf_btns}</div>"
        f"<button type='button' id='dtc-chart-refresh' class='btn-sm btn-ghost'>"
        f"{refresh_lbl}</button></div>"
        "<div class='chart-wrap'>"
        "<canvas id='dtc-candle-canvas' width='960' height='300' "
        f"data-default-tf='{escape(timeframe)}'></canvas></div>"
        f"<p class='hint' style='margin:6px 0 0'>{overlay_hint}</p></div>"
        "<div class='hud-grid'>"
        f"<div class='card'><h4 style='margin:0 0 6px'>{fgi_title}</h4>"
        f"<div id='dtc-fgi-gauge-wrap' class='fgi-gauge-wrap'>{gauge_svg}</div>"
        "<p style='margin:6px 0 4px'><span id='dtc-hud-regime-badge' class='badge info'>"
        f"{escape(hud.regime.value)}</span></p>"
        f"<p id='dtc-hud-advice' style='margin:0;font-size:13px'>{escape(advice_txt)}</p></div>"
        f"<div class='card'><h4 style='margin:0 0 10px'>{dd_title}</h4>"
        f"<span class='badge {dd_cls}'>{dd_ratio:.1f}%</span>"
        "<div class='dd-track'>"
        f"<div class='dd-fill {dd_cls}' style='width:{dd_ratio:.1f}%'></div></div>"
        f"<p style='margin:8px 0 0;font-size:13px'>{escape(dd_sub)}</p>"
        f"<p class='hint' style='margin:8px 0 0'>{dd_hint}</p></div>"
        f"<div class='card'><h4 style='margin:0 0 10px'>{macro_title}</h4>"
        f"{macro_body}</div></div>"
    )