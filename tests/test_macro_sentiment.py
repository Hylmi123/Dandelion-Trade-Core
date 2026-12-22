from datetime import UTC, datetime, timedelta
from decimal import Decimal

from src.fundamentals import (
    EventImpactTier,
    GlobalMacroEvaluator,
    MacroEventCalendar,
    MacroEventSpec,
    MacroEventType,
    SentimentBucket,
    SentimentRegimeCombiner,
    TimestampedMetricPoint,
    classify_sentiment_bucket,
)
from src.regime import MacroBias, MarketRegime, MTFRegimeSnapshot, SwingStructure

_NOW = datetime(2026, 12, 22, 19, 0, 0, tzinfo=UTC)


def _snap(regime: MarketRegime, *, funding_z: float | None = None) -> MTFRegimeSnapshot:
    return MTFRegimeSnapshot(
        symbol="BTC/USDT:USDT",
        timestamp=_NOW,
        regime=regime,
        macro_bias=MacroBias.BEARISH if regime == MarketRegime.TREND_DOWN else MacroBias.BULLISH,
        macro_structure=SwingStructure.MIXED,
        primary_structure=SwingStructure.MIXED,
        funding_zscore=funding_z,
        risk_multiplier=Decimal(1),
        allow_new_entries=True,
        allow_swing_long=regime == MarketRegime.TREND_UP,
        allow_swing_short=regime == MarketRegime.TREND_DOWN,
        allow_scalp_long=True,
        allow_scalp_short=True,
        bars_in_regime=5,
        reason="test snapshot",
    )


def test_macro_calendar_active_fomc_surprise_and_halving_ignored() -> None:
    events = [
        MacroEventSpec(
            event_id="cpi_prev",
            event_type=MacroEventType.CPI,
            scheduled_utc=_NOW - timedelta(days=5),
            impact_tier=EventImpactTier.HIGH,
            actual=Decimal("3.2"),
            forecast=Decimal("2.9"),
            surprise_std=Decimal("0.1"),
        ),
        MacroEventSpec(
            event_id="fomc_now",
            event_type=MacroEventType.FOMC,
            scheduled_utc=_NOW + timedelta(minutes=10),
            impact_tier=EventImpactTier.HIGH,
            pre_window_minutes=15,
            post_window_minutes=90,
            actual=Decimal("4.5"),  # not yet released -> MUST NOT leak into latest_surprise!
            forecast=Decimal("4.25"),
            surprise_std=Decimal("0.25"),
        ),
        MacroEventSpec(
            event_id="halving_info",
            event_type=MacroEventType.HALVING_EPOCH,
            scheduled_utc=_NOW,
            impact_tier=EventImpactTier.HIGH,
        ),
    ]
    state = MacroEventCalendar(events).evaluate(_NOW)
    assert state.in_active_window is True
    assert state.active_event_ids == ("fomc_now",)
    assert state.block_scalp_entries is True
    assert state.event_risk_multiplier == Decimal("0.5")
    assert state.minutes_to_next_high_impact == 10
    assert state.latest_high_impact_surprise == Decimal(3)  # strictly from released CPI only


def test_global_macro_evaluator_risk_off_and_stale_handling() -> None:
    evaluator = GlobalMacroEvaluator()
    vix = [
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(hours=2),
            available_at_utc=_NOW - timedelta(hours=1),
            value=Decimal(31),
        )
    ]
    hy = [
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(hours=2),
            available_at_utc=_NOW - timedelta(hours=1),
            value=Decimal("5.2"),
        )
    ]
    old_dxy = [
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(days=20),
            available_at_utc=_NOW - timedelta(days=15),
            value=Decimal(104),
        )
    ]
    state = evaluator.evaluate(
        as_of_utc=_NOW,
        vix_history=vix,
        hy_oas_history=hy,
        dxy_history=old_dxy,
    )
    assert state.macro_risk_off is True
    assert state.macro_risk_multiplier == Decimal("0.5")
    assert state.stale_feeds == ("dxy",)


def test_sentiment_regime_matrix_follows_trend_and_throttles_risk() -> None:
    assert classify_sentiment_bucket(None) == SentimentBucket.UNAVAILABLE
    assert classify_sentiment_bucket(Decimal(18)) == SentimentBucket.EXTREME_FEAR
    assert classify_sentiment_bucket(Decimal(32)) == SentimentBucket.FEAR
    assert classify_sentiment_bucket(Decimal(88)) == SentimentBucket.EXTREME_GREED

    combiner = SentimentRegimeCombiner()
    extreme_fear = [
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(days=1),
            available_at_utc=_NOW - timedelta(hours=4),
            value=Decimal(20),
        ),
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(hours=1),
            available_at_utc=_NOW - timedelta(minutes=30),
            value=Decimal(15),
        ),
    ]
    extreme_greed = [
        TimestampedMetricPoint(
            observation_at_utc=_NOW - timedelta(hours=1),
            available_at_utc=_NOW - timedelta(minutes=30),
            value=Decimal(86),
        )
    ]

    # TREND_DOWN + EXTREME_FEAR: stay in trend, tighten exits, cut sizing to 0.65
    d_down = combiner.combine(
        as_of_utc=_NOW,
        regime_snapshot=_snap(MarketRegime.TREND_DOWN),
        fgi_history=extreme_fear,
    )
    assert d_down.allow_trend_follow is True
    assert d_down.fgi_delta == Decimal(-5)
    assert d_down.tighten_trailing is True
    assert d_down.combined_risk_multiplier == Decimal("0.65")

    # TREND_UP + FEAR: healthy wall-of-worry trend keeps full risk_multiplier = 1
    d_up_fear = combiner.combine(
        as_of_utc=_NOW,
        regime_snapshot=_snap(MarketRegime.TREND_UP),
        fgi_history=extreme_fear,
    )
    assert d_up_fear.allow_trend_follow is True
    assert d_up_fear.combined_risk_multiplier == Decimal(1)

    # TREND_UP + EXTREME_GREED + hot funding: squeeze defense
    d_up_greed = combiner.combine(
        as_of_utc=_NOW,
        regime_snapshot=_snap(MarketRegime.TREND_UP, funding_z=2.4),
        fgi_history=extreme_greed,
    )
    assert d_up_greed.tighten_trailing is True
    assert d_up_greed.combined_risk_multiplier == Decimal("0.65")

    # RANGE_SIDEWAYS + EXTREME_FEAR: block scalp & throttle strongly
    d_range = combiner.combine(
        as_of_utc=_NOW,
        regime_snapshot=_snap(MarketRegime.RANGE_SIDEWAYS),
        fgi_history=extreme_fear,
    )
    assert d_range.block_scalp_entries is True
    assert d_range.combined_risk_multiplier == Decimal("0.40")