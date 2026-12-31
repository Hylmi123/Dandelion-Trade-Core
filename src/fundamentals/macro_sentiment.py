from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.execution.multi_account_allocator import RiskAdjustmentContext
from src.fundamentals.crypto_flows import TimestampedMetricPoint, select_point_in_time_series
from src.regime.mtf_regime import MarketRegime, MTFRegimeSnapshot


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


class MacroEventType(str, Enum):
    """Scheduled macroeconomic and crypto-calendar events."""

    FOMC = "FOMC"
    CPI = "CPI"
    NFP = "NFP"
    PCE = "PCE"
    OPTIONS_EXPIRY = "OPTIONS_EXPIRY"
    HALVING_EPOCH = "HALVING_EPOCH"


class EventImpactTier(str, Enum):
    """Expected volatility/spread impact severity of a scheduled event."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class SentimentBucket(str, Enum):
    """Discretized Fear & Greed sentiment state."""

    UNAVAILABLE = "UNAVAILABLE"
    EXTREME_FEAR = "EXTREME_FEAR"
    FEAR = "FEAR"
    NEUTRAL = "NEUTRAL"
    GREED = "GREED"
    EXTREME_GREED = "EXTREME_GREED"


class MacroEventSpec(BaseModel):
    """Structured scheduled event with optional consensus-vs-actual numeric surprise."""

    model_config = ConfigDict(frozen=True)

    event_id: str = Field(..., min_length=2)
    event_type: MacroEventType
    scheduled_utc: datetime
    impact_tier: EventImpactTier = Field(default=EventImpactTier.HIGH)
    pre_window_minutes: int = Field(default=15, ge=0, le=720)
    post_window_minutes: int = Field(default=90, ge=0, le=1440)
    actual: Decimal | None = None
    forecast: Decimal | None = None
    surprise_std: Decimal | None = Field(default=None, gt=Decimal(0))

    @field_validator("scheduled_utc")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "MacroEventSpec.scheduled_utc")

    def standardized_surprise(self) -> Decimal | None:
        """Return (actual - forecast) / surprise_std when all values are present."""
        if self.actual is None or self.forecast is None or self.surprise_std is None:
            return None
        return (self.actual - self.forecast) / self.surprise_std


class EventWindowState(BaseModel):
    """Execution guardrails derived from scheduled macro events as of timestamp."""

    model_config = ConfigDict(frozen=True)

    as_of_utc: datetime
    in_active_window: bool
    active_event_ids: tuple[str, ...]
    highest_active_tier: EventImpactTier | None = None
    minutes_to_next_high_impact: int | None = None
    latest_high_impact_surprise: Decimal | None = None
    block_scalp_entries: bool
    event_risk_multiplier: Decimal = Field(..., gt=Decimal(0), le=Decimal(1))
    reason: str


class MacroEventCalendar:
    """Deterministic calendar preventing stop-hunt spread damage during FOMC/CPI windows."""

    def __init__(self, events: Sequence[MacroEventSpec] = ()) -> None:
        self._events: tuple[MacroEventSpec, ...] = tuple(
            sorted(events, key=lambda item: item.scheduled_utc)
        )

    @property
    def events(self) -> tuple[MacroEventSpec, ...]:
        return self._events

    def evaluate(self, as_of_utc: datetime) -> EventWindowState:
        utc_now = _ensure_utc(as_of_utc, "as_of_utc")
        active_ids: list[str] = []
        highest_tier: EventImpactTier | None = None
        next_high_minutes: int | None = None
        latest_surprise: Decimal | None = None

        tier_rank = {
            EventImpactTier.LOW: 1,
            EventImpactTier.MEDIUM: 2,
            EventImpactTier.HIGH: 3,
        }

        for event in self._events:
            # Halving is descriptive only (N=4 sample size); never throttle execution on it.
            if event.event_type == MacroEventType.HALVING_EPOCH:
                continue

            start = event.scheduled_utc - timedelta(minutes=event.pre_window_minutes)
            end = event.scheduled_utc + timedelta(minutes=event.post_window_minutes)

            if start <= utc_now <= end:
                active_ids.append(event.event_id)
                if highest_tier is None or tier_rank[event.impact_tier] > tier_rank[highest_tier]:
                    highest_tier = event.impact_tier

            if event.impact_tier == EventImpactTier.HIGH:
                if event.scheduled_utc > utc_now:
                    mins = int((event.scheduled_utc - utc_now).total_seconds() // 60)
                    if next_high_minutes is None or mins < next_high_minutes:
                        next_high_minutes = mins
                else:
                    surprise = event.standardized_surprise()
                    if surprise is not None:
                        latest_surprise = surprise

        if highest_tier == EventImpactTier.HIGH:
            block_scalp = True
            mult = Decimal("0.5")
            reason = f"HIGH-impact macro window active ({','.join(active_ids)})."
        elif highest_tier == EventImpactTier.MEDIUM:
            block_scalp = False
            mult = Decimal("0.75")
            reason = f"MEDIUM-impact macro window active ({','.join(active_ids)})."
        else:
            block_scalp = False
            mult = Decimal(1)
            reason = "no active macro event window"

        return EventWindowState(
            as_of_utc=utc_now,
            in_active_window=bool(active_ids),
            active_event_ids=tuple(active_ids),
            highest_active_tier=highest_tier,
            minutes_to_next_high_impact=next_high_minutes,
            latest_high_impact_surprise=latest_surprise,
            block_scalp_entries=block_scalp,
            event_risk_multiplier=mult,
            reason=reason,
        )


_DEFAULT_2027_FOMC_UTC: tuple[tuple[str, datetime], ...] = (
    ("fomc-2027-01", datetime(2027, 1, 27, 19, 0, tzinfo=UTC)),
    ("fomc-2027-03", datetime(2027, 3, 17, 18, 0, tzinfo=UTC)),
    ("fomc-2027-04", datetime(2027, 4, 28, 18, 0, tzinfo=UTC)),
    ("fomc-2027-06", datetime(2027, 6, 9, 18, 0, tzinfo=UTC)),
    ("fomc-2027-07", datetime(2027, 7, 28, 18, 0, tzinfo=UTC)),
    ("fomc-2027-09", datetime(2027, 9, 15, 18, 0, tzinfo=UTC)),
    ("fomc-2027-11", datetime(2027, 11, 17, 19, 0, tzinfo=UTC)),
)

_DEFAULT_2027_CPI_UTC: tuple[tuple[str, datetime], ...] = (
    ("cpi-2027-01", datetime(2027, 1, 13, 13, 30, tzinfo=UTC)),
    ("cpi-2027-02", datetime(2027, 2, 11, 13, 30, tzinfo=UTC)),
    ("cpi-2027-03", datetime(2027, 3, 10, 13, 30, tzinfo=UTC)),
    ("cpi-2027-04", datetime(2027, 4, 13, 12, 30, tzinfo=UTC)),
    ("cpi-2027-05", datetime(2027, 5, 12, 12, 30, tzinfo=UTC)),
    ("cpi-2027-06", datetime(2027, 6, 10, 12, 30, tzinfo=UTC)),
    ("cpi-2027-07", datetime(2027, 7, 14, 12, 30, tzinfo=UTC)),
    ("cpi-2027-08", datetime(2027, 8, 11, 12, 30, tzinfo=UTC)),
    ("cpi-2027-09", datetime(2027, 9, 14, 12, 30, tzinfo=UTC)),
    ("cpi-2027-10", datetime(2027, 10, 14, 12, 30, tzinfo=UTC)),
    ("cpi-2027-11", datetime(2027, 11, 10, 13, 30, tzinfo=UTC)),
    ("cpi-2027-12", datetime(2027, 12, 10, 13, 30, tzinfo=UTC)),
)


def build_default_macro_calendar() -> MacroEventCalendar:
    """Return built-in official 2027 Federal Reserve FOMC & BLS US CPI calendar."""
    events: list[MacroEventSpec] = [
        MacroEventSpec(
            event_id=eid,
            event_type=MacroEventType.FOMC,
            scheduled_utc=dt,
            impact_tier=EventImpactTier.HIGH,
        )
        for eid, dt in _DEFAULT_2027_FOMC_UTC
    ]
    events.extend(
        MacroEventSpec(
            event_id=eid,
            event_type=MacroEventType.CPI,
            scheduled_utc=dt,
            impact_tier=EventImpactTier.HIGH,
        )
        for eid, dt in _DEFAULT_2027_CPI_UTC
    )
    return MacroEventCalendar(events)


class GlobalMacroConfig(BaseModel):
    """Thresholds and TTL limits for slow global liquidity & cross-asset stress filters."""

    model_config = ConfigDict(frozen=True)

    vix_stress_threshold: Decimal = Field(default=Decimal(25), gt=Decimal(0))
    hy_oas_stress_threshold: Decimal = Field(default=Decimal("4.5"), gt=Decimal(0))
    net_liq_contraction_pct_threshold: Decimal = Field(default=Decimal("-0.02"), lt=Decimal(0))
    dxy_spike_pct_threshold: Decimal = Field(default=Decimal("0.02"), gt=Decimal(0))
    macro_ttl_seconds: int = Field(default=604_800, gt=0)
    stale_feed_risk_multiplier: Decimal = Field(
        default=Decimal("0.9"),
        gt=Decimal(0),
        le=Decimal(1),
    )


class GlobalMacroState(BaseModel):
    """Point-in-time global macro risk-off filter (cold path, never triggers 5m entries)."""

    model_config = ConfigDict(frozen=True)

    as_of_utc: datetime
    latest_vix: Decimal | None = None
    latest_hy_oas: Decimal | None = None
    net_liquidity_roc_pct: Decimal | None = None
    dxy_roc_pct: Decimal | None = None
    macro_risk_off: bool
    macro_risk_multiplier: Decimal = Field(..., gt=Decimal(0), le=Decimal(1))
    stale_feeds: tuple[str, ...] = ()
    reason: str


class GlobalMacroEvaluator:
    """Evaluates slow macro liquidity and equity/credit stress conditions."""

    def __init__(self, config: GlobalMacroConfig | None = None) -> None:
        self._config: GlobalMacroConfig = config or GlobalMacroConfig()

    def evaluate(
        self,
        *,
        as_of_utc: datetime,
        vix_history: Sequence[TimestampedMetricPoint] = (),
        hy_oas_history: Sequence[TimestampedMetricPoint] = (),
        us_net_liquidity_history: Sequence[TimestampedMetricPoint] = (),
        dxy_history: Sequence[TimestampedMetricPoint] = (),
    ) -> GlobalMacroState:
        utc_now = _ensure_utc(as_of_utc, "as_of_utc")
        stale: list[str] = []
        stress_flags: list[str] = []

        latest_vix: Decimal | None = None
        if vix_history:
            vis, is_stale = select_point_in_time_series(
                vix_history,
                as_of_utc=utc_now,
                ttl_seconds=self._config.macro_ttl_seconds,
            )
            if is_stale:
                stale.append("vix")
            elif vis:
                latest_vix = vis[-1].value
                if latest_vix >= self._config.vix_stress_threshold:
                    stress_flags.append(f"VIX={latest_vix}")

        latest_oas: Decimal | None = None
        if hy_oas_history:
            vis, is_stale = select_point_in_time_series(
                hy_oas_history,
                as_of_utc=utc_now,
                ttl_seconds=self._config.macro_ttl_seconds,
            )
            if is_stale:
                stale.append("hy_oas")
            elif vis:
                latest_oas = vis[-1].value
                if latest_oas >= self._config.hy_oas_stress_threshold:
                    stress_flags.append(f"HY_OAS={latest_oas}")

        net_liq_roc: Decimal | None = None
        if us_net_liquidity_history:
            vis, is_stale = select_point_in_time_series(
                us_net_liquidity_history,
                as_of_utc=utc_now,
                ttl_seconds=self._config.macro_ttl_seconds,
            )
            if is_stale:
                stale.append("us_net_liquidity")
            elif len(vis) >= 2 and vis[0].value > Decimal(0):
                net_liq_roc = (vis[-1].value - vis[0].value) / vis[0].value
                if net_liq_roc <= self._config.net_liq_contraction_pct_threshold:
                    stress_flags.append(f"NetLiq_ROC={net_liq_roc:.2%}")

        dxy_roc: Decimal | None = None
        if dxy_history:
            vis, is_stale = select_point_in_time_series(
                dxy_history,
                as_of_utc=utc_now,
                ttl_seconds=self._config.macro_ttl_seconds,
            )
            if is_stale:
                stale.append("dxy")
            elif len(vis) >= 2 and vis[0].value > Decimal(0):
                dxy_roc = (vis[-1].value - vis[0].value) / vis[0].value
                if dxy_roc >= self._config.dxy_spike_pct_threshold:
                    stress_flags.append(f"DXY_ROC={dxy_roc:.2%}")

        risk_off = bool(stress_flags)
        mult = Decimal(1)
        if len(stress_flags) >= 2:
            mult = Decimal("0.5")
        elif len(stress_flags) == 1:
            mult = Decimal("0.75")
        if stale:
            mult = min(mult, self._config.stale_feed_risk_multiplier)

        notes: list[str] = []
        if stress_flags:
            notes.append(f"macro risk-off ({', '.join(stress_flags)})")
        if stale:
            notes.append(f"stale macro feeds: {','.join(stale)}")

        return GlobalMacroState(
            as_of_utc=utc_now,
            latest_vix=latest_vix,
            latest_hy_oas=latest_oas,
            net_liquidity_roc_pct=net_liq_roc,
            dxy_roc_pct=dxy_roc,
            macro_risk_off=risk_off,
            macro_risk_multiplier=mult,
            stale_feeds=tuple(stale),
            reason="normal macro conditions" if not notes else "; ".join(notes),
        )


def classify_sentiment_bucket(fgi_value: Decimal | None) -> SentimentBucket:
    """Bucket a 0-100 Fear & Greed reading without letting extremes override trend."""
    if fgi_value is None:
        return SentimentBucket.UNAVAILABLE
    if fgi_value < Decimal(25):
        return SentimentBucket.EXTREME_FEAR
    if fgi_value < Decimal(40):
        return SentimentBucket.FEAR
    if fgi_value < Decimal(60):
        return SentimentBucket.NEUTRAL
    if fgi_value < Decimal(80):
        return SentimentBucket.GREED
    return SentimentBucket.EXTREME_GREED


class CombinedMacroSentimentDecision(BaseModel):
    """Unified output of Fear & Greed x Trend Regime, macro events, and global liquidity."""

    model_config = ConfigDict(frozen=True)

    as_of_utc: datetime
    fgi_value: Decimal | None = None
    fgi_delta: Decimal | None = None
    sentiment_bucket: SentimentBucket
    regime: MarketRegime
    allow_trend_follow: bool
    block_scalp_entries: bool
    tighten_trailing: bool
    combined_risk_multiplier: Decimal = Field(..., ge=Decimal(0), le=Decimal(1))
    stale_feeds: tuple[str, ...] = ()
    risk_context: RiskAdjustmentContext
    reason: str


class SentimentRegimeCombiner:
    """Maps Fear & Greed x MTFRegime into trend-following sizing & tighter exit guidance."""

    def __init__(
        self,
        *,
        fgi_ttl_seconds: int = 172_800,
        crowded_funding_z_threshold: float = 2.0,
    ) -> None:
        self._fgi_ttl_seconds = fgi_ttl_seconds
        self._crowded_funding_z_threshold = crowded_funding_z_threshold

    def combine(
        self,
        *,
        as_of_utc: datetime,
        regime_snapshot: MTFRegimeSnapshot,
        fgi_history: Sequence[TimestampedMetricPoint] = (),
        funding_zscore: float | None = None,
        event_state: EventWindowState | None = None,
        macro_state: GlobalMacroState | None = None,
    ) -> CombinedMacroSentimentDecision:
        utc_now = _ensure_utc(as_of_utc, "as_of_utc")
        stale: list[str] = []
        fgi_val: Decimal | None = None
        fgi_delta: Decimal | None = None

        if fgi_history:
            vis_fgi, is_stale = select_point_in_time_series(
                fgi_history,
                as_of_utc=utc_now,
                ttl_seconds=self._fgi_ttl_seconds,
            )
            if is_stale:
                stale.append("fear_greed")
            elif vis_fgi:
                fgi_val = vis_fgi[-1].value
                if len(vis_fgi) >= 2:
                    fgi_delta = vis_fgi[-1].value - vis_fgi[-2].value

        bucket = classify_sentiment_bucket(fgi_val)
        eff_funding_z = (
            funding_zscore if funding_zscore is not None else regime_snapshot.funding_zscore
        )
        hot_funding = (
            eff_funding_z is not None and eff_funding_z >= self._crowded_funding_z_threshold
        )

        # Core policy: follow valid trends even during extreme fear, but tighten risk & trailing
        regime = regime_snapshot.regime
        ext_mult = Decimal(1)
        block_scalp = False
        tighten_trailing = regime_snapshot.recommend_tighter_exits
        allow_trend_follow = regime in (MarketRegime.TREND_UP, MarketRegime.TREND_DOWN)
        notes: list[str] = []

        if regime == MarketRegime.TREND_DOWN and bucket == SentimentBucket.EXTREME_FEAR:
            ext_mult = min(ext_mult, Decimal("0.65"))
            tighten_trailing = True
            notes.append("TREND_DOWN + EXTREME_FEAR: keep short trend, tighten trailing")
        elif regime == MarketRegime.TREND_UP and bucket in (
            SentimentBucket.EXTREME_FEAR,
            SentimentBucket.FEAR,
        ):
            notes.append("TREND_UP + FEAR: wall-of-worry healthy trend")
        elif regime == MarketRegime.TREND_UP and bucket == SentimentBucket.EXTREME_GREED:
            if hot_funding:
                ext_mult = min(ext_mult, Decimal("0.65"))
                tighten_trailing = True
                notes.append("TREND_UP + EXTREME_GREED + hot funding: squeeze protection")
            else:
                ext_mult = min(ext_mult, Decimal("0.85"))
                notes.append("TREND_UP + EXTREME_GREED: modestly reduced sizing")
        elif regime == MarketRegime.RANGE_SIDEWAYS and bucket == SentimentBucket.EXTREME_FEAR:
            ext_mult = min(ext_mult, Decimal("0.40"))
            block_scalp = True
            tighten_trailing = True
            notes.append("RANGE_SIDEWAYS + EXTREME_FEAR: avoid panic whipsaw")

        if event_state is not None:
            ext_mult = min(ext_mult, event_state.event_risk_multiplier)
            block_scalp = block_scalp or event_state.block_scalp_entries
            if event_state.in_active_window:
                tighten_trailing = True
                notes.append(event_state.reason)

        if macro_state is not None:
            ext_mult = min(ext_mult, macro_state.macro_risk_multiplier)
            stale.extend(macro_state.stale_feeds)
            if macro_state.macro_risk_off:
                tighten_trailing = True
                notes.append(macro_state.reason)

        if "fear_greed" in stale:
            ext_mult = min(ext_mult, Decimal("0.90"))
            notes.append("stale fear_greed feed")

        risk_ctx = regime_snapshot.to_risk_adjustment_context(
            external_risk_multiplier=ext_mult,
            extra_notes="; ".join(notes),
        )
        return CombinedMacroSentimentDecision(
            as_of_utc=utc_now,
            fgi_value=fgi_val,
            fgi_delta=fgi_delta,
            sentiment_bucket=bucket,
            regime=regime,
            allow_trend_follow=allow_trend_follow,
            block_scalp_entries=block_scalp,
            tighten_trailing=tighten_trailing,
            combined_risk_multiplier=risk_ctx.risk_multiplier,
            stale_feeds=tuple(stale),
            risk_context=risk_ctx,
            reason="baseline regime" if not notes else "; ".join(notes),
        )