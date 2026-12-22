import math
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.fees.fee_registry import ExecutionRole, VenueFeeProfile, evaluate_cost_gate
from src.models.schemas import OrderSide


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


def _extract_base_asset(symbol: str) -> str:
    return symbol.split("/", maxsplit=1)[0].strip().upper()


def compute_pairwise_correlation(
    series_a: Sequence[float],
    series_b: Sequence[float],
    *,
    min_samples: int = 15,
) -> float | None:
    """Compute trailing aligned Pearson correlation in [-1, 1]; None if insufficient/constant."""
    common_len = min(len(series_a), len(series_b))
    if common_len < min_samples:
        return None
    a_tail = list(series_a[-common_len:])
    b_tail = list(series_b[-common_len:])
    if not (all(math.isfinite(v) for v in a_tail) and all(math.isfinite(v) for v in b_tail)):
        return None
    if math.isclose(max(a_tail), min(a_tail), rel_tol=1e-9, abs_tol=1e-12):
        return None
    if math.isclose(max(b_tail), min(b_tail), rel_tol=1e-9, abs_tol=1e-12):
        return None

    arr_a: NDArray[np.float64] = np.asarray(a_tail, dtype=np.float64)
    arr_b: NDArray[np.float64] = np.asarray(b_tail, dtype=np.float64)
    corr_mat: NDArray[np.float64] = np.asarray(np.corrcoef(arr_a, arr_b), dtype=np.float64)
    val = float(corr_mat[0, 1])
    if not math.isfinite(val):
        return None
    return min(1.0, max(-1.0, val))


class CandidateMarketInput(BaseModel):
    """Per-symbol snapshot supplied to the multi-coin universe scanner."""

    model_config = ConfigDict(frozen=True)

    symbol: str = Field(..., min_length=3)
    is_linear_swap: bool = True
    is_active: bool = True
    quote_volume_24h_usdt: Decimal = Field(..., ge=Decimal(0))
    spread_pct: Decimal = Field(..., ge=Decimal(0))
    in_band_bid_liquidity_usdt: Decimal = Field(..., ge=Decimal(0))
    in_band_ask_liquidity_usdt: Decimal = Field(..., ge=Decimal(0))
    atr_pct: Decimal = Field(..., gt=Decimal(0))
    tsmom_return: Decimal | None = None
    returns_history: tuple[float, ...] = ()
    side: OrderSide = Field(default=OrderSide.LONG)
    funding_rate_per_interval: Decimal = Field(default=Decimal(0))


class UniverseScannerConfig(BaseModel):
    """Hard filters and correlation-diversity caps for multi-coin selection."""

    model_config = ConfigDict(frozen=True)

    min_volume_24h_usdt: Decimal = Field(default=Decimal(20_000_000), ge=Decimal(0))
    max_spread_pct: Decimal = Field(default=Decimal("0.0015"), gt=Decimal(0))
    min_in_band_liquidity_usdt: Decimal = Field(default=Decimal(50_000), ge=Decimal(0))
    expected_move_atr_mult: Decimal = Field(default=Decimal("2.5"), gt=Decimal(0))
    min_move_to_cost_ratio: Decimal = Field(default=Decimal("4.0"), gt=Decimal(0))
    entry_role: ExecutionRole = Field(default=ExecutionRole.MAKER)
    exit_role: ExecutionRole = Field(default=ExecutionRole.MAKER)
    estimated_slippage_pct: Decimal = Field(default=Decimal(0), ge=Decimal(0))
    expected_holding_hours: Decimal = Field(default=Decimal(4), ge=Decimal(0))
    max_pairwise_correlation: float = Field(default=0.85, gt=0.0, le=1.0)
    min_correlation_samples: int = Field(default=15, ge=5)
    max_selected_symbols: int = Field(default=5, ge=1, le=50)
    core_symbols: frozenset[str] = Field(default=frozenset({"BTC", "ETH"}))


class UniverseCandidateDecision(BaseModel):
    """Audit decision explaining why each symbol was selected or rejected."""

    model_config = ConfigDict(frozen=True)

    symbol: str
    selected: bool
    passed_hard_filters: bool
    score: Decimal
    move_to_cost_ratio: Decimal | None = None
    min_side_liquidity_usdt: Decimal
    max_corr_with_selected: float | None = None
    rejection_reason: str | None = None


class UniverseScanResult(BaseModel):
    """Ordered diversified shortlist produced by MultiCoinUniverseScanner."""

    model_config = ConfigDict(frozen=True)

    as_of_utc: datetime
    exchange_id: str
    total_scanned: int
    selected_symbols: tuple[str, ...]
    decisions: tuple[UniverseCandidateDecision, ...]

    @field_validator("as_of_utc")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "UniverseScanResult.as_of_utc")


class MultiCoinUniverseScanner:
    """Filters and ranks linear perpetual pairs by liquidity, fees, and correlation diversity."""

    def __init__(self, config: UniverseScannerConfig | None = None) -> None:
        self._config: UniverseScannerConfig = config or UniverseScannerConfig()

    @property
    def config(self) -> UniverseScannerConfig:
        return self._config

    def _compute_quality_score(
        self,
        candidate: CandidateMarketInput,
        *,
        min_side_liq: Decimal,
        move_to_cost_ratio: Decimal | None,
    ) -> Decimal:
        mtc_pts = min(float(move_to_cost_ratio or Decimal(0)), 15.0) * 4.0
        mom_pts = min(abs(float(candidate.tsmom_return or Decimal(0))), 0.25) * 100.0
        liq_pts = math.log10(max(1.0, float(min_side_liq))) * 3.0
        spread_penalty = float(candidate.spread_pct) * 10_000.0 * 0.5
        raw_score = mtc_pts + mom_pts + liq_pts - spread_penalty
        return Decimal(str(round(raw_score, 6)))

    def scan(
        self,
        candidates: Sequence[CandidateMarketInput],
        *,
        fee_profile: VenueFeeProfile,
        as_of_utc: datetime,
        allow_altcoin_entries: bool = True,
    ) -> UniverseScanResult:
        utc_now = _ensure_utc(as_of_utc, "as_of_utc")
        passed_pool: list[tuple[CandidateMarketInput, Decimal, Decimal | None, Decimal]] = []
        rejected: list[UniverseCandidateDecision] = []

        for cand in candidates:
            min_side_liq = min(
                cand.in_band_bid_liquidity_usdt,
                cand.in_band_ask_liquidity_usdt,
            )
            reason: str | None = None
            base = _extract_base_asset(cand.symbol)

            if not cand.is_active or not cand.is_linear_swap:
                reason = "Inactive or non-linear-swap market."
            elif not allow_altcoin_entries and base not in self._config.core_symbols:
                reason = "Altcoin entries paused (BTC.D drain / breadth guard)."
            elif cand.quote_volume_24h_usdt < self._config.min_volume_24h_usdt:
                reason = (
                    f"24h volume ({cand.quote_volume_24h_usdt:.0f}) below minimum "
                    f"({self._config.min_volume_24h_usdt:.0f})."
                )
            elif cand.spread_pct > self._config.max_spread_pct:
                reason = (
                    f"Spread ({cand.spread_pct:.6f}) exceeds maximum "
                    f"({self._config.max_spread_pct:.6f})."
                )
            elif min_side_liq < self._config.min_in_band_liquidity_usdt:
                reason = (
                    f"Min-side L2 liquidity ({min_side_liq:.2f}) below minimum "
                    f"({self._config.min_in_band_liquidity_usdt:.2f})."
                )

            mtc_ratio: Decimal | None = None
            if reason is None:
                expected_move = cand.atr_pct * self._config.expected_move_atr_mult
                cost_res = evaluate_cost_gate(
                    fee_profile,
                    expected_move_pct=expected_move,
                    entry_role=self._config.entry_role,
                    exit_role=self._config.exit_role,
                    spread_pct=cand.spread_pct,
                    estimated_slippage_pct=self._config.estimated_slippage_pct,
                    holding_hours=self._config.expected_holding_hours,
                    funding_rate_per_interval=cand.funding_rate_per_interval,
                    side=cand.side,
                    min_move_to_cost_ratio=self._config.min_move_to_cost_ratio,
                    is_api_order=True,
                    now_utc=utc_now,
                )
                mtc_ratio = cost_res.move_to_cost_ratio
                if not cost_res.approved:
                    reason = cost_res.rejection_reason or "Rejected by venue cost gate."

            if reason is not None:
                rejected.append(
                    UniverseCandidateDecision(
                        symbol=cand.symbol,
                        selected=False,
                        passed_hard_filters=False,
                        score=Decimal(0),
                        move_to_cost_ratio=mtc_ratio,
                        min_side_liquidity_usdt=min_side_liq,
                        rejection_reason=reason,
                    )
                )
                continue

            score = self._compute_quality_score(
                cand,
                min_side_liq=min_side_liq,
                move_to_cost_ratio=mtc_ratio,
            )
            passed_pool.append((cand, min_side_liq, mtc_ratio, score))

        # Deterministic ranking: highest score first, then symbol ascending
        passed_pool.sort(key=lambda item: (-item[3], item[0].symbol))

        selected_items: list[CandidateMarketInput] = []
        selected_decisions: list[UniverseCandidateDecision] = []
        diversity_rejected: list[UniverseCandidateDecision] = []

        for cand, min_side_liq, mtc_ratio, score in passed_pool:
            if len(selected_items) >= self._config.max_selected_symbols:
                diversity_rejected.append(
                    UniverseCandidateDecision(
                        symbol=cand.symbol,
                        selected=False,
                        passed_hard_filters=True,
                        score=score,
                        move_to_cost_ratio=mtc_ratio,
                        min_side_liquidity_usdt=min_side_liq,
                        rejection_reason=f"Selection cap ({self._config.max_selected_symbols}) full.",
                    )
                )
                continue

            max_abs_corr: float | None = None
            for existing in selected_items:
                corr = compute_pairwise_correlation(
                    cand.returns_history,
                    existing.returns_history,
                    min_samples=self._config.min_correlation_samples,
                )
                if corr is not None:
                    abs_c = abs(corr)
                    max_abs_corr = abs_c if max_abs_corr is None else max(max_abs_corr, abs_c)

            if max_abs_corr is not None and max_abs_corr >= self._config.max_pairwise_correlation:
                diversity_rejected.append(
                    UniverseCandidateDecision(
                        symbol=cand.symbol,
                        selected=False,
                        passed_hard_filters=True,
                        score=score,
                        move_to_cost_ratio=mtc_ratio,
                        min_side_liquidity_usdt=min_side_liq,
                        max_corr_with_selected=max_abs_corr,
                        rejection_reason=(
                            f"Correlation ({max_abs_corr:.2f}) >= limit "
                            f"({self._config.max_pairwise_correlation:.2f})."
                        ),
                    )
                )
                continue

            selected_items.append(cand)
            selected_decisions.append(
                UniverseCandidateDecision(
                    symbol=cand.symbol,
                    selected=True,
                    passed_hard_filters=True,
                    score=score,
                    move_to_cost_ratio=mtc_ratio,
                    min_side_liquidity_usdt=min_side_liq,
                    max_corr_with_selected=max_abs_corr,
                )
            )

        all_decisions = (*selected_decisions, *diversity_rejected, *rejected)
        return UniverseScanResult(
            as_of_utc=utc_now,
            exchange_id=fee_profile.exchange_id,
            total_scanned=len(candidates),
            selected_symbols=tuple(c.symbol for c in selected_items),
            decisions=all_decisions,
        )