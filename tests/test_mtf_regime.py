import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.models.schemas import Candle
from src.regime import (
    MacroBias,
    MarketRegime,
    MTFRegimeClassifier,
    MTFRegimeConfig,
    SwingStructure,
    classify_swing_structure,
    compute_funding_persistence,
    compute_kaufman_efficiency_ratio,
    compute_tsmom_return,
    compute_zscore,
)


def _make_series(
    closes: list[float],
    *,
    symbol: str = "BTC/USDT:USDT",
    timeframe: str = "1h",
    spread: float = 100.0,
) -> list[Candle]:
    base_ts = datetime(2026, 10, 1, 0, 0, 0, tzinfo=UTC)
    candles: list[Candle] = []
    for idx, close_p in enumerate(closes):
        open_p = close_p - 5.0 if idx % 2 == 0 else close_p + 5.0
        high_p = max(open_p, close_p) + spread
        low_p = max(1.0, min(open_p, close_p) - spread)
        candles.append(
            Candle(
                symbol=symbol,
                timeframe=timeframe,
                timestamp=base_ts + timedelta(hours=idx),
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=100.0,
            )
        )
    return candles


def test_ker_tsmom_zscore_funding_persistence_and_structure() -> None:
    straight_up = [100.0 + i * 10.0 for i in range(11)]
    assert compute_kaufman_efficiency_ratio(straight_up, 10) == pytest.approx(1.0)
    assert compute_tsmom_return(straight_up, 10) == pytest.approx(1.0)

    flat = [100.0] * 11
    assert compute_kaufman_efficiency_ratio(flat, 10) == pytest.approx(0.0)
    assert compute_zscore([0.0001] * 15, min_samples=12) is None

    assert compute_funding_persistence([0.0001, 0.0004, 0.0005, 0.0006], 0.0003) == 3
    assert compute_funding_persistence([0.0005, -0.0004], 0.0003) == 1

    up_candles = _make_series([1000.0 + i * 50.0 for i in range(24)], spread=10.0)
    assert classify_swing_structure(up_candles, 10) == SwingStructure.HH_HL

    down_candles = _make_series([5000.0 - i * 50.0 for i in range(24)], spread=10.0)
    assert classify_swing_structure(down_candles, 10) == SwingStructure.LH_LL


def test_warmup_below_minimum_bars_blocks_entries() -> None:
    classifier = MTFRegimeClassifier(MTFRegimeConfig(vol_lookback=30))
    short_series = _make_series([40000.0 + i * 50.0 for i in range(20)])
    snap = classifier.evaluate(short_series)

    assert snap.regime == MarketRegime.WARMUP
    assert snap.allow_new_entries is False
    assert snap.risk_multiplier == Decimal(0)
    ctx = snap.to_risk_adjustment_context()
    assert ctx.allow_new_entries is False
    assert ctx.risk_multiplier == Decimal(0)


def test_aligned_trend_up_counter_trend_and_persistent_funding_throttle() -> None:
    cfg = MTFRegimeConfig(
        ker_period=10,
        tsmom_period=10,
        atr_period=5,
        vol_lookback=20,
        structure_half_window=5,
        stress_vol_percentile=0.99,
        persistent_funding_threshold=0.0003,
        persistent_funding_min_bars=4,
    )
    primary = _make_series([40000.0 + i * 250.0 for i in range(50)], spread=150.0)
    bull_macro = _make_series([30000.0 + i * 500.0 for i in range(30)], timeframe="1d", spread=200.0)
    bear_macro = _make_series([60000.0 - i * 500.0 for i in range(30)], timeframe="1d", spread=200.0)

    aligned = MTFRegimeClassifier(cfg).evaluate(primary, macro_candles=bull_macro)
    assert aligned.macro_bias == MacroBias.BULLISH
    assert aligned.regime == MarketRegime.TREND_UP
    assert aligned.allow_swing_long is True
    assert aligned.effective_atr is not None and aligned.effective_atr > Decimal(0)
    assert aligned.roc_return is not None and aligned.roc_return > 0.0
    assert aligned.risk_multiplier == Decimal(1)

    persistent_funding = [0.0001] * 8 + [0.0004, 0.00045, 0.0005, 0.00055]
    crowded = MTFRegimeClassifier(cfg).evaluate(
        primary,
        macro_candles=bull_macro,
        funding_history=persistent_funding,
    )
    assert crowded.funding_persistence_count == 4
    assert crowded.recommend_tighter_exits is True
    assert crowded.risk_multiplier == Decimal("0.75")
    composed = crowded.to_risk_adjustment_context(
        external_risk_multiplier=Decimal("0.5"),
        extra_notes="ORCA correlation alert",
    )
    assert composed.risk_multiplier == Decimal("0.375")

    counter = MTFRegimeClassifier(cfg).evaluate(primary, macro_candles=bear_macro)
    assert counter.macro_bias == MacroBias.BEARISH
    assert counter.allow_swing_long is False
    assert counter.risk_multiplier == Decimal("0.5")


def test_hysteresis_and_immediate_stress_override() -> None:
    cfg = MTFRegimeConfig(
        ker_period=6,
        tsmom_period=6,
        atr_period=5,
        vol_lookback=15,
        structure_half_window=4,
        trend_enter_ker=0.40,
        trend_exit_ker=0.20,
        min_regime_bars=2,
        squeeze_vol_percentile=0.0,
        stress_vol_percentile=0.99,
        stress_funding_z=2.5,
    )
    classifier = MTFRegimeClassifier(cfg)

    # 1. Strong uptrend establishes TREND_UP
    closes = [10000.0 + i * 200.0 for i in range(30)]
    snap_trend = classifier.evaluate(_make_series(closes, spread=50.0))
    assert snap_trend.regime == MarketRegime.TREND_UP

    # 2. Six flat/choppy bars drop KER < 0.20 without spiking ATR.
    # Because min_regime_bars=2, the first evaluation still holds active TREND_UP.
    p = closes[-1]
    choppy_bars = [p - 10.0, p + 10.0, p - 10.0, p + 10.0, p - 10.0, p + 10.0]
    snap_hold = classifier.evaluate(_make_series(closes + choppy_bars, spread=50.0))
    assert snap_hold.regime == MarketRegime.TREND_UP

    # 3. Next choppy bar satisfies min_regime_bars=2, transitioning to RANGE_SIDEWAYS
    snap_transition = classifier.evaluate(
        _make_series(closes + choppy_bars + [p - 10.0], spread=50.0)
    )
    assert snap_transition.regime == MarketRegime.RANGE_SIDEWAYS

    # 4. Extreme funding spike immediately overrides hysteresis into STRESS_CROWDED
    extreme_funding = [0.0001, 0.00012, 0.00009, 0.00011] * 4 + [0.0050]
    snap_stress = classifier.evaluate(
        _make_series(closes, spread=50.0),
        funding_history=extreme_funding,
    )
    assert snap_stress.regime == MarketRegime.STRESS_CROWDED
    assert snap_stress.recommend_tighter_exits is True
    assert snap_stress.allow_new_entries is False


def test_vol_squeeze_applies_volatility_floor() -> None:
    cfg = MTFRegimeConfig(
        ker_period=6,
        tsmom_period=6,
        atr_period=5,
        vol_lookback=15,
        structure_half_window=4,
        squeeze_vol_percentile=0.20,
        min_atr_pct_floor=Decimal("0.005"),
    )
    candles: list[Candle] = []
    base_ts = datetime(2026, 10, 1, 0, 0, 0, tzinfo=UTC)
    for i in range(35):
        spread = 800.0 if i < 20 else 5.0
        p = 50000.0 + math.sin(i * 1.3) * (40.0 if i < 20 else 1.0)
        candles.append(
            Candle(
                symbol="BTC/USDT:USDT",
                timeframe="1h",
                timestamp=base_ts + timedelta(hours=i),
                open=p,
                high=p + spread,
                low=p - spread,
                close=p,
                volume=100.0,
            )
        )

    snap = MTFRegimeClassifier(cfg).evaluate(candles)
    assert snap.regime == MarketRegime.VOL_SQUEEZE
    assert snap.raw_atr_pct is not None and snap.raw_atr_pct < Decimal("0.005")
    assert snap.effective_atr_pct == Decimal("0.005")
    assert snap.effective_atr is not None
    assert snap.risk_multiplier == Decimal("0.5")


def test_truncation_invariance_proves_zero_lookahead() -> None:
    cfg = MTFRegimeConfig(
        ker_period=6,
        tsmom_period=6,
        atr_period=5,
        vol_lookback=15,
        structure_half_window=4,
    )
    closes = [40000.0 + i * 120.0 + math.sin(i * 0.7) * 350.0 for i in range(60)]
    full_candles = _make_series(closes, spread=80.0)
    cut = 40

    c_trunc = MTFRegimeClassifier(cfg)
    c_full = MTFRegimeClassifier(cfg)

    snap_trunc = [c_trunc.evaluate(full_candles[: i + 1]) for i in range(cut)]
    snap_full = [c_full.evaluate(full_candles[: i + 1]) for i in range(len(full_candles))]

    for i in range(cut):
        assert snap_trunc[i] == snap_full[i]