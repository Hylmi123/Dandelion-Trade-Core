import math
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.execution.multi_account_allocator import RiskAdjustmentContext
from src.models.schemas import Candle


class MacroBias(str, Enum):
    """Higher-timeframe (1W / 1D) directional bias."""

    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"


class SwingStructure(str, Enum):
    """Causal swing high/low market structure classification."""

    HH_HL = "HH_HL"
    LH_LL = "LH_LL"
    MIXED = "MIXED"


class MarketRegime(str, Enum):
    """Fluid trading regime state controlling sleeve permissions and risk throttling."""

    WARMUP = "WARMUP"
    TREND_UP = "TREND_UP"
    TREND_DOWN = "TREND_DOWN"
    RANGE_SIDEWAYS = "RANGE_SIDEWAYS"
    VOL_SQUEEZE = "VOL_SQUEEZE"
    STRESS_CROWDED = "STRESS_CROWDED"


class MTFRegimeConfig(BaseModel):
    """Validated parameters for causal multi-timeframe regime classification."""

    model_config = ConfigDict(frozen=True)

    ker_period: int = Field(default=14, ge=2)
    tsmom_period: int = Field(default=20, ge=2)
    roc_period: int = Field(default=5, ge=1)
    atr_period: int = Field(default=14, ge=2)
    vol_lookback: int = Field(default=60, ge=10)
    structure_half_window: int = Field(default=10, ge=2)
    min_funding_samples: int = Field(default=12, ge=3)
    persistent_funding_threshold: float = Field(default=0.0003, gt=0.0)
    persistent_funding_min_bars: int = Field(default=6, ge=1)

    trend_enter_ker: float = Field(default=0.35, gt=0.0, lt=1.0)
    trend_exit_ker: float = Field(default=0.20, ge=0.0, lt=1.0)
    min_tsmom_pct: float = Field(default=0.01, gt=0.0)
    squeeze_vol_percentile: float = Field(default=0.15, ge=0.0, lt=0.5)
    stress_vol_percentile: float = Field(default=0.95, gt=0.5, le=1.0)
    stress_funding_z: float = Field(default=2.5, gt=0.0)
    min_atr_pct_floor: Decimal = Field(default=Decimal("0.002"), gt=Decimal(0))
    min_regime_bars: int = Field(default=2, ge=1, le=20)

    allow_counter_trend_swing: bool = Field(default=False)
    allow_scalp_in_range: bool = Field(default=True)
    counter_trend_risk_multiplier: Decimal = Field(
        default=Decimal("0.5"),
        ge=Decimal(0),
        le=Decimal(1),
    )
    range_risk_multiplier: Decimal = Field(
        default=Decimal("0.5"),
        ge=Decimal(0),
        le=Decimal(1),
    )
    squeeze_risk_multiplier: Decimal = Field(
        default=Decimal("0.5"),
        ge=Decimal(0),
        le=Decimal(1),
    )
    stress_risk_multiplier: Decimal = Field(
        default=Decimal(0),
        ge=Decimal(0),
        le=Decimal(1),
    )

    @model_validator(mode="after")
    def _validate_hysteresis(self) -> "MTFRegimeConfig":
        if self.trend_exit_ker >= self.trend_enter_ker:
            raise ValueError(
                f"trend_exit_ker ({self.trend_exit_ker}) must be < "
                f"trend_enter_ker ({self.trend_enter_ker})."
            )
        return self


class MTFRegimeSnapshot(BaseModel):
    """Immutable causal regime evaluation emitted for execution routing and telemetry."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    timestamp: datetime
    regime: MarketRegime
    macro_bias: MacroBias
    macro_structure: SwingStructure
    primary_structure: SwingStructure
    ker: float | None = Field(default=None, ge=0.0, le=1.0)
    tsmom_return: float | None = None
    roc_return: float | None = None
    raw_atr_pct: Decimal | None = Field(default=None, ge=Decimal(0))
    effective_atr_pct: Decimal | None = Field(default=None, ge=Decimal(0))
    effective_atr: Decimal | None = Field(default=None, ge=Decimal(0))
    atr_percentile: float | None = Field(default=None, ge=0.0, le=1.0)
    funding_zscore: float | None = None
    funding_persistence_count: int = Field(default=0, ge=0)
    recommend_tighter_exits: bool = False
    risk_multiplier: Decimal = Field(..., ge=Decimal(0), le=Decimal(1))
    allow_new_entries: bool
    allow_swing_long: bool
    allow_swing_short: bool
    allow_scalp_long: bool
    allow_scalp_short: bool
    bars_in_regime: int = Field(..., ge=1)
    reason: str

    def to_risk_adjustment_context(
        self,
        *,
        external_risk_multiplier: Decimal = Decimal(1),
        external_block_new_entries: bool = False,
        extra_notes: str = "",
    ) -> RiskAdjustmentContext:
        """Convert regime state (with optional Track-B throttles) into Modul 2B context."""
        if not external_risk_multiplier.is_finite() or not (
            Decimal(0) <= external_risk_multiplier <= Decimal(1)
        ):
            raise ValueError(
                "external_risk_multiplier must be finite and within [0, 1], "
                f"got {external_risk_multiplier!r}."
            )
        combined_mult = min(Decimal(1), self.risk_multiplier * external_risk_multiplier)
        allow_entries = (
            self.allow_new_entries
            and not external_block_new_entries
            and combined_mult > Decimal(0)
        )
        notes = self.reason if not extra_notes else f"{self.reason} | {extra_notes}"
        return RiskAdjustmentContext(
            risk_multiplier=combined_mult,
            regime_label=self.regime.value,
            allow_new_entries=allow_entries,
            skip_scalp_in_post_funding_caution=True,
            notes=notes,
        )


def compute_kaufman_efficiency_ratio(closes: Sequence[float], period: int) -> float | None:
    """Compute causal Kaufman Efficiency Ratio in [0.0, 1.0] (0=choppy, 1=clean trend)."""
    if period < 1 or len(closes) < period + 1:
        return None
    window = closes[-(period + 1) :]
    if not all(math.isfinite(p) for p in window):
        return None
    net_change = abs(window[-1] - window[0])
    total_path = sum(abs(window[i] - window[i - 1]) for i in range(1, len(window)))
    if total_path <= 0.0:
        return 0.0
    return min(1.0, max(0.0, net_change / total_path))


def compute_tsmom_return(closes: Sequence[float], period: int) -> float | None:
    """Compute causal time-series momentum return (C_t - C_{t-period}) / C_{t-period}."""
    if period < 1 or len(closes) < period + 1:
        return None
    start = closes[-(period + 1)]
    end = closes[-1]
    if not (math.isfinite(start) and math.isfinite(end)) or start <= 0.0:
        return None
    return (end - start) / start


def compute_atr_pct_series(candles: Sequence[Candle], period: int) -> list[float]:
    """Compute causal Wilder ATR / Close series (length = len(candles) - period)."""
    if period < 1 or len(candles) < period + 1:
        return []

    true_ranges: list[float] = []
    for i in range(1, len(candles)):
        cur = candles[i]
        prev_close = candles[i - 1].close
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev_close),
            abs(cur.low - prev_close),
        )
        true_ranges.append(tr)

    if len(true_ranges) < period:
        return []

    atr = sum(true_ranges[:period]) / float(period)
    atr_pcts: list[float] = []
    first_close = candles[period].close
    if first_close > 0.0 and math.isfinite(atr):
        atr_pcts.append(atr / first_close)

    for idx in range(period, len(true_ranges)):
        atr = ((atr * (period - 1)) + true_ranges[idx]) / float(period)
        close_p = candles[idx + 1].close
        if close_p > 0.0 and math.isfinite(atr):
            atr_pcts.append(atr / close_p)

    return atr_pcts


def compute_atr_percentile(atr_pcts: Sequence[float], lookback: int) -> float | None:
    """Compute causal empirical percentile rank of the latest normalized ATR value."""
    if lookback < 1 or len(atr_pcts) < lookback:
        return None
    window = atr_pcts[-lookback:]
    current = window[-1]
    if not math.isfinite(current):
        return None
    count_le = sum(1 for val in window if val <= current)
    return min(1.0, max(0.0, count_le / float(len(window))))


def classify_swing_structure(candles: Sequence[Candle], half_window: int) -> SwingStructure:
    """Classify HH_HL vs LH_LL using strictly causal split windows (no future pivot peek)."""
    if half_window < 1 or len(candles) < half_window * 2:
        return SwingStructure.MIXED
    prev_slice = candles[-(half_window * 2) : -half_window]
    curr_slice = candles[-half_window:]
    prev_high = max(c.high for c in prev_slice)
    prev_low = min(c.low for c in prev_slice)
    curr_high = max(c.high for c in curr_slice)
    curr_low = min(c.low for c in curr_slice)
    if curr_high > prev_high and curr_low > prev_low:
        return SwingStructure.HH_HL
    if curr_high < prev_high and curr_low < prev_low:
        return SwingStructure.LH_LL
    return SwingStructure.MIXED


def compute_zscore(values: Sequence[float], min_samples: int) -> float | None:
    """Compute causal population z-score of the latest value; None if variance is zero."""
    if len(values) < min_samples:
        return None
    if not all(math.isfinite(v) for v in values):
        return None
    min_v = min(values)
    max_v = max(values)
    if min_v == max_v or math.isclose(min_v, max_v, rel_tol=1e-9, abs_tol=1e-12):
        return None
    n = float(len(values))
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    if var <= 1e-15:
        return None
    std = math.sqrt(var)
    return (values[-1] - mean) / std


def compute_funding_persistence(values: Sequence[float], abs_threshold: float) -> int:
    """Count trailing consecutive funding bars with same sign and |rate| >= abs_threshold."""
    if not values or abs_threshold <= 0.0:
        return 0
    latest = values[-1]
    if not math.isfinite(latest) or abs(latest) < abs_threshold:
        return 0
    positive_sign = latest > 0.0
    streak = 0
    for val in reversed(values):
        if not math.isfinite(val) or abs(val) < abs_threshold or (val > 0.0) != positive_sign:
            break
        streak += 1
    return streak


def _validate_sorted_symbol(candles: Sequence[Candle], label: str) -> None:
    if not candles:
        raise ValueError(f"{label} candles sequence must not be empty.")
    sym = candles[0].symbol
    for idx in range(len(candles)):
        if candles[idx].symbol != sym:
            raise ValueError(
                f"{label} symbol mismatch at index {idx}: '{candles[idx].symbol}' != '{sym}'."
            )
        if idx > 0 and candles[idx].timestamp <= candles[idx - 1].timestamp:
            raise ValueError(f"{label} timestamps must be strictly increasing at index {idx}.")


class MTFRegimeClassifier:
    """Stateful causal multi-timeframe regime detector with hysteresis & volatility floor."""

    def __init__(self, config: MTFRegimeConfig | None = None) -> None:
        self._config: MTFRegimeConfig = config or MTFRegimeConfig()
        self._active_regime: dict[str, MarketRegime] = {}
        self._bars_in_regime: dict[str, int] = {}
        self._pending_regime: dict[str, tuple[MarketRegime, int]] = {}

    @property
    def config(self) -> MTFRegimeConfig:
        return self._config

    def reset(self, symbol: str | None = None) -> None:
        if symbol is None:
            self._active_regime.clear()
            self._bars_in_regime.clear()
            self._pending_regime.clear()
            return
        self._active_regime.pop(symbol, None)
        self._bars_in_regime.pop(symbol, None)
        self._pending_regime.pop(symbol, None)

    def _evaluate_macro_bias(
        self,
        macro_candles: Sequence[Candle] | None,
    ) -> tuple[MacroBias, SwingStructure]:
        if macro_candles is None:
            return MacroBias.NEUTRAL, SwingStructure.MIXED
        _validate_sorted_symbol(macro_candles, "macro_candles")
        structure = classify_swing_structure(macro_candles, self._config.structure_half_window)
        closes = [c.close for c in macro_candles]
        macro_mom = compute_tsmom_return(closes, self._config.tsmom_period)

        if structure == SwingStructure.HH_HL and (macro_mom is None or macro_mom >= 0.0):
            return MacroBias.BULLISH, structure
        if structure == SwingStructure.LH_LL and (macro_mom is None or macro_mom <= 0.0):
            return MacroBias.BEARISH, structure
        if macro_mom is not None:
            if macro_mom >= self._config.min_tsmom_pct:
                return MacroBias.BULLISH, structure
            if macro_mom <= -self._config.min_tsmom_pct:
                return MacroBias.BEARISH, structure
        return MacroBias.NEUTRAL, structure

    def _apply_hysteresis(
        self,
        symbol: str,
        candidate: MarketRegime,
        *,
        immediate_override: bool,
    ) -> tuple[MarketRegime, int]:
        current = self._active_regime.get(symbol)
        if current is None or current == MarketRegime.WARMUP or immediate_override:
            self._active_regime[symbol] = candidate
            self._bars_in_regime[symbol] = 1
            self._pending_regime.pop(symbol, None)
            return candidate, 1

        if candidate == current:
            bars = self._bars_in_regime.get(symbol, 0) + 1
            self._bars_in_regime[symbol] = bars
            self._pending_regime.pop(symbol, None)
            return current, bars

        pending_target, pending_count = self._pending_regime.get(symbol, (candidate, 0))
        if pending_target == candidate:
            pending_count += 1
        else:
            pending_target = candidate
            pending_count = 1

        if pending_count >= self._config.min_regime_bars:
            self._active_regime[symbol] = candidate
            self._bars_in_regime[symbol] = 1
            self._pending_regime.pop(symbol, None)
            return candidate, 1

        self._pending_regime[symbol] = (pending_target, pending_count)
        bars = self._bars_in_regime.get(symbol, 1) + 1
        self._bars_in_regime[symbol] = bars
        return current, bars

    def evaluate(
        self,
        primary_candles: Sequence[Candle],
        *,
        macro_candles: Sequence[Candle] | None = None,
        funding_history: Sequence[float] = (),
    ) -> MTFRegimeSnapshot:
        """Evaluate fluid MTF regime using strictly causal indicators (data <= latest bar)."""
        _validate_sorted_symbol(primary_candles, "primary_candles")
        latest = primary_candles[-1]
        symbol = latest.symbol

        if macro_candles is not None and macro_candles and macro_candles[0].symbol != symbol:
            raise ValueError(
                f"Symbol mismatch between primary ('{symbol}') and "
                f"macro ('{macro_candles[0].symbol}')."
            )

        macro_bias, macro_structure = self._evaluate_macro_bias(macro_candles)
        primary_structure = classify_swing_structure(
            primary_candles,
            self._config.structure_half_window,
        )
        closes = [c.close for c in primary_candles]
        ker = compute_kaufman_efficiency_ratio(closes, self._config.ker_period)
        tsmom = compute_tsmom_return(closes, self._config.tsmom_period)
        roc_return = compute_tsmom_return(closes, self._config.roc_period)
        atr_series = compute_atr_pct_series(primary_candles, self._config.atr_period)
        raw_atr_pct = Decimal(str(atr_series[-1])) if atr_series else None
        effective_atr_pct = (
            max(raw_atr_pct, self._config.min_atr_pct_floor)
            if raw_atr_pct is not None
            else None
        )
        effective_atr = (
            effective_atr_pct * Decimal(str(latest.close))
            if effective_atr_pct is not None
            else None
        )
        atr_pct_rank = compute_atr_percentile(atr_series, self._config.vol_lookback)
        funding_z = compute_zscore(funding_history, self._config.min_funding_samples)
        funding_streak = compute_funding_persistence(
            funding_history,
            self._config.persistent_funding_threshold,
        )
        persistent_crowding = funding_streak >= self._config.persistent_funding_min_bars

        if ker is None or tsmom is None or atr_pct_rank is None:
            regime, bars_in = self._apply_hysteresis(
                symbol,
                MarketRegime.WARMUP,
                immediate_override=True,
            )
            return MTFRegimeSnapshot(
                symbol=symbol,
                timestamp=latest.timestamp,
                regime=regime,
                macro_bias=macro_bias,
                macro_structure=macro_structure,
                primary_structure=primary_structure,
                ker=ker,
                tsmom_return=tsmom,
                roc_return=roc_return,
                raw_atr_pct=raw_atr_pct,
                effective_atr_pct=effective_atr_pct,
                effective_atr=effective_atr,
                atr_percentile=atr_pct_rank,
                funding_zscore=funding_z,
                funding_persistence_count=funding_streak,
                recommend_tighter_exits=False,
                risk_multiplier=Decimal(0),
                allow_new_entries=False,
                allow_swing_long=False,
                allow_swing_short=False,
                allow_scalp_long=False,
                allow_scalp_short=False,
                bars_in_regime=bars_in,
                reason="Insufficient candle history for causal MTF regime classification.",
            )

        extreme_vol = atr_pct_rank >= self._config.stress_vol_percentile
        extreme_funding = funding_z is not None and abs(funding_z) >= self._config.stress_funding_z
        if extreme_vol or extreme_funding:
            reasons: list[str] = []
            if extreme_vol:
                reasons.append(f"atr_pct_rank={atr_pct_rank:.2f}")
            if extreme_funding and funding_z is not None:
                reasons.append(f"funding_z={funding_z:.2f}")
            regime, bars_in = self._apply_hysteresis(
                symbol,
                MarketRegime.STRESS_CROWDED,
                immediate_override=True,
            )
            stress_mult = self._config.stress_risk_multiplier
            return MTFRegimeSnapshot(
                symbol=symbol,
                timestamp=latest.timestamp,
                regime=regime,
                macro_bias=macro_bias,
                macro_structure=macro_structure,
                primary_structure=primary_structure,
                ker=ker,
                tsmom_return=tsmom,
                roc_return=roc_return,
                raw_atr_pct=raw_atr_pct,
                effective_atr_pct=effective_atr_pct,
                effective_atr=effective_atr,
                atr_percentile=atr_pct_rank,
                funding_zscore=funding_z,
                funding_persistence_count=funding_streak,
                recommend_tighter_exits=True,
                risk_multiplier=stress_mult,
                allow_new_entries=stress_mult > Decimal(0),
                allow_swing_long=False,
                allow_swing_short=False,
                allow_scalp_long=False,
                allow_scalp_short=False,
                bars_in_regime=bars_in,
                reason=f"STRESS_CROWDED override triggered ({', '.join(reasons)}).",
            )

        current = self._active_regime.get(symbol)
        in_trend = current in (MarketRegime.TREND_UP, MarketRegime.TREND_DOWN)
        ker_threshold = self._config.trend_exit_ker if in_trend else self._config.trend_enter_ker

        if ker >= ker_threshold and tsmom >= self._config.min_tsmom_pct:
            candidate = MarketRegime.TREND_UP
        elif ker >= ker_threshold and tsmom <= -self._config.min_tsmom_pct:
            candidate = MarketRegime.TREND_DOWN
        elif atr_pct_rank <= self._config.squeeze_vol_percentile:
            candidate = MarketRegime.VOL_SQUEEZE
        else:
            candidate = MarketRegime.RANGE_SIDEWAYS

        regime, bars_in = self._apply_hysteresis(
            symbol,
            candidate,
            immediate_override=False,
        )

        allow_swing_long = False
        allow_swing_short = False
        allow_scalp_long = False
        allow_scalp_short = False
        allow_new_entries = True
        risk_mult = Decimal(1)

        if regime == MarketRegime.TREND_UP:
            aligned = macro_bias != MacroBias.BEARISH
            if aligned:
                allow_swing_long = True
                allow_scalp_long = True
                risk_mult = Decimal(1)
                reason = (
                    f"TREND_UP aligned with macro={macro_bias.value} "
                    f"(KER={ker:.2f}, TSMOM={tsmom:.2%})."
                )
            else:
                allow_swing_long = self._config.allow_counter_trend_swing
                allow_scalp_long = True
                risk_mult = self._config.counter_trend_risk_multiplier
                reason = (
                    f"TREND_UP counter to macro={macro_bias.value}; risk throttled "
                    f"to {risk_mult}."
                )
        elif regime == MarketRegime.TREND_DOWN:
            aligned = macro_bias != MacroBias.BULLISH
            if aligned:
                allow_swing_short = True
                allow_scalp_short = True
                risk_mult = Decimal(1)
                reason = (
                    f"TREND_DOWN aligned with macro={macro_bias.value} "
                    f"(KER={ker:.2f}, TSMOM={tsmom:.2%})."
                )
            else:
                allow_swing_short = self._config.allow_counter_trend_swing
                allow_scalp_short = True
                risk_mult = self._config.counter_trend_risk_multiplier
                reason = (
                    f"TREND_DOWN counter to macro={macro_bias.value}; risk throttled "
                    f"to {risk_mult}."
                )
        elif regime == MarketRegime.VOL_SQUEEZE:
            risk_mult = self._config.squeeze_risk_multiplier
            allow_scalp_long = macro_bias != MacroBias.BEARISH
            allow_scalp_short = macro_bias != MacroBias.BULLISH
            reason = (
                f"VOL_SQUEEZE detected (atr_pct_rank={atr_pct_rank:.2f}); "
                "trend swing paused & volatility floor enforced."
            )
        else:
            risk_mult = self._config.range_risk_multiplier
            allow_scalp_long = self._config.allow_scalp_in_range
            allow_scalp_short = self._config.allow_scalp_in_range
            allow_new_entries = allow_scalp_long or allow_scalp_short
            reason = (
                f"RANGE_SIDEWAYS (KER={ker:.2f}); trend breakout/swing paused to save fees."
            )

        tighter_exits = persistent_crowding or (
            funding_z is not None and abs(funding_z) >= 2.0
        )
        if persistent_crowding:
            risk_mult = min(risk_mult, Decimal("0.75"))
            reason = f"{reason} | persistent funding streak={funding_streak}"

        return MTFRegimeSnapshot(
            symbol=symbol,
            timestamp=latest.timestamp,
            regime=regime,
            macro_bias=macro_bias,
            macro_structure=macro_structure,
            primary_structure=primary_structure,
            ker=ker,
            tsmom_return=tsmom,
            roc_return=roc_return,
            raw_atr_pct=raw_atr_pct,
            effective_atr_pct=effective_atr_pct,
            effective_atr=effective_atr,
            atr_percentile=atr_pct_rank,
            funding_zscore=funding_z,
            funding_persistence_count=funding_streak,
            recommend_tighter_exits=tighter_exits,
            risk_multiplier=risk_mult,
            allow_new_entries=allow_new_entries,
            allow_swing_long=allow_swing_long,
            allow_swing_short=allow_swing_short,
            allow_scalp_long=allow_scalp_long,
            allow_scalp_short=allow_scalp_short,
            bars_in_regime=bars_in,
            reason=reason,
        )