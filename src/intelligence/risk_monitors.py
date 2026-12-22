import math
from collections import deque
from collections.abc import Mapping, Sequence
from decimal import Decimal
from enum import Enum

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ORCAAlertLevel(str, Enum):
    """Cross-coin correlation herding alert level."""

    NORMAL = "NORMAL"
    ELEVATED = "ELEVATED"
    CRITICAL = "CRITICAL"


class ORCAConfig(BaseModel):
    """Thresholds for spectral correlation early-warning monitoring."""

    model_config = ConfigDict(frozen=True)

    min_assets: int = Field(default=2, ge=2)
    min_samples: int = Field(default=20, ge=5)
    lookback: int = Field(default=60, ge=10)
    elevated_dom_ratio: float = Field(default=0.60, gt=0.0, le=1.0)
    critical_dom_ratio: float = Field(default=0.75, gt=0.0, le=1.0)
    elevated_eff_rank_ratio: float = Field(default=0.50, gt=0.0, le=1.0)
    critical_eff_rank_ratio: float = Field(default=0.35, gt=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> "ORCAConfig":
        if self.elevated_dom_ratio >= self.critical_dom_ratio:
            raise ValueError("elevated_dom_ratio must be < critical_dom_ratio.")
        if self.critical_eff_rank_ratio >= self.elevated_eff_rank_ratio:
            raise ValueError("critical_eff_rank_ratio must be < elevated_eff_rank_ratio.")
        return self


class ORCASnapshot(BaseModel):
    """Spectral summary of the multi-coin correlation matrix."""

    model_config = ConfigDict(frozen=True)

    asset_count: int = Field(..., ge=0)
    dominant_eigenvalue_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    effective_rank: float | None = Field(default=None, ge=0.0)
    effective_rank_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    alert_level: ORCAAlertLevel
    recommended_risk_multiplier: Decimal = Field(..., gt=Decimal(0), le=Decimal(1))
    max_correlated_positions_cap: int = Field(..., ge=1)
    reason: str


def compute_correlation_spectrum(
    asset_returns: Mapping[str, Sequence[float]],
    *,
    min_assets: int = 2,
    min_samples: int = 20,
    lookback: int = 60,
) -> tuple[int, float, float, float] | None:
    """Return (asset_count, dom_eig_ratio, eff_rank, eff_rank_ratio) or None if insufficient."""
    usable_rows: list[list[float]] = []
    for series in asset_returns.values():
        if len(series) < min_samples:
            continue
        tail = list(series[-lookback:])
        if not all(math.isfinite(v) for v in tail):
            continue
        if max(tail) == min(tail) or math.isclose(max(tail), min(tail), rel_tol=1e-9, abs_tol=1e-12):
            continue
        usable_rows.append(tail)

    if len(usable_rows) < min_assets:
        return None

    common_len = min(len(row) for row in usable_rows)
    if common_len < min_samples:
        return None

    aligned = np.asarray([row[-common_len:] for row in usable_rows], dtype=np.float64)
    corr: NDArray[np.float64] = np.asarray(np.corrcoef(aligned), dtype=np.float64)
    if corr.ndim != 2 or not bool(np.all(np.isfinite(corr))):
        return None

    raw_eigvals: NDArray[np.float64] = np.asarray(np.linalg.eigvalsh(corr), dtype=np.float64)
    eigvals = [max(0.0, float(v)) for v in raw_eigvals]
    total = sum(eigvals)
    if total <= 0.0:
        return None

    probs = [v / total for v in eigvals if v > 0.0]
    dom_ratio = max(probs)
    entropy = -sum(p * math.log(p) for p in probs)
    eff_rank = math.exp(entropy)
    n_assets = len(usable_rows)
    eff_rank_ratio = min(1.0, max(0.0, eff_rank / float(n_assets)))
    return n_assets, dom_ratio, eff_rank, eff_rank_ratio


class ORCACorrelationMonitor:
    """Online spectral correlation herding detector (arXiv Apr 2026 style)."""

    def __init__(self, config: ORCAConfig | None = None) -> None:
        self._config: ORCAConfig = config or ORCAConfig()

    def evaluate(self, asset_returns: Mapping[str, Sequence[float]]) -> ORCASnapshot:
        spectrum = compute_correlation_spectrum(
            asset_returns,
            min_assets=self._config.min_assets,
            min_samples=self._config.min_samples,
            lookback=self._config.lookback,
        )
        if spectrum is None:
            return ORCASnapshot(
                asset_count=len(asset_returns),
                alert_level=ORCAAlertLevel.NORMAL,
                recommended_risk_multiplier=Decimal(1),
                max_correlated_positions_cap=3,
                reason="insufficient aligned asset return history for ORCA spectrum",
            )

        n_assets, dom_ratio, eff_rank, eff_rank_ratio = spectrum
        if (
            dom_ratio >= self._config.critical_dom_ratio
            or eff_rank_ratio <= self._config.critical_eff_rank_ratio
        ):
            return ORCASnapshot(
                asset_count=n_assets,
                dominant_eigenvalue_ratio=dom_ratio,
                effective_rank=eff_rank,
                effective_rank_ratio=eff_rank_ratio,
                alert_level=ORCAAlertLevel.CRITICAL,
                recommended_risk_multiplier=Decimal("0.5"),
                max_correlated_positions_cap=1,
                reason=(
                    f"CRITICAL herding (dom_eig={dom_ratio:.2f}, eff_rank={eff_rank:.2f}/{n_assets})"
                ),
            )
        if (
            dom_ratio >= self._config.elevated_dom_ratio
            or eff_rank_ratio <= self._config.elevated_eff_rank_ratio
        ):
            return ORCASnapshot(
                asset_count=n_assets,
                dominant_eigenvalue_ratio=dom_ratio,
                effective_rank=eff_rank,
                effective_rank_ratio=eff_rank_ratio,
                alert_level=ORCAAlertLevel.ELEVATED,
                recommended_risk_multiplier=Decimal("0.75"),
                max_correlated_positions_cap=2,
                reason=(
                    f"ELEVATED correlation (dom_eig={dom_ratio:.2f}, "
                    f"eff_rank={eff_rank:.2f}/{n_assets})"
                ),
            )
        return ORCASnapshot(
            asset_count=n_assets,
            dominant_eigenvalue_ratio=dom_ratio,
            effective_rank=eff_rank,
            effective_rank_ratio=eff_rank_ratio,
            alert_level=ORCAAlertLevel.NORMAL,
            recommended_risk_multiplier=Decimal(1),
            max_correlated_positions_cap=3,
            reason=f"normal dispersion (dom_eig={dom_ratio:.2f}, eff_rank={eff_rank:.2f}/{n_assets})",
        )


class ResidualizedGarchBOCPDConfig(BaseModel):
    """Parameters for causal GARCH(1,1) volatility filtering + Student-t BOCPD."""

    model_config = ConfigDict(frozen=True)

    garch_omega: float = Field(default=2e-5, gt=0.0)
    garch_alpha: float = Field(default=0.08, ge=0.0, lt=1.0)
    garch_beta: float = Field(default=0.87, ge=0.0, lt=1.0)
    init_variance: float = Field(default=4e-4, gt=0.0)
    hazard_rate: float = Field(default=0.04, gt=0.0, lt=1.0)
    prior_mu: float = 0.0
    prior_kappa: float = Field(default=0.1, gt=0.0)
    prior_alpha: float = Field(default=2.0, gt=0.5)
    prior_beta: float = Field(default=2.0, gt=0.0)
    max_run_length: int = Field(default=120, ge=10, le=500)
    short_run_horizon: int = Field(default=3, ge=0, le=20)
    break_prob_threshold: float = Field(default=0.50, gt=0.0, lt=1.0)

    @model_validator(mode="after")
    def _validate_stationarity(self) -> "ResidualizedGarchBOCPDConfig":
        if self.garch_alpha + self.garch_beta >= 1.0:
            raise ValueError("GARCH(1,1) requires garch_alpha + garch_beta < 1.0.")
        return self


class BOCPDState(BaseModel):
    """Online diagnostic emitted after ingesting one bar return."""

    model_config = ConfigDict(frozen=True)

    conditional_vol: float
    standardized_residual: float
    changepoint_prob: float = Field(..., ge=0.0, le=1.0)
    short_run_prob: float = Field(..., ge=0.0, le=1.0)
    map_run_length: int = Field(..., ge=0)
    break_detected: bool
    recommended_risk_multiplier: Decimal = Field(..., gt=Decimal(0), le=Decimal(1))


def _student_t_log_pdf(x: float, mu: float, kappa: float, alpha: float, beta: float) -> float:
    df = 2.0 * alpha
    scale_sq = (beta * (kappa + 1.0)) / (alpha * kappa)
    diff = x - mu
    return (
        math.lgamma((df + 1.0) / 2.0)
        - math.lgamma(df / 2.0)
        - 0.5 * math.log(df * math.pi * scale_sq)
        - ((df + 1.0) / 2.0) * math.log(1.0 + (diff * diff) / (df * scale_sq))
    )


class ResidualizedGarchBOCPD:
    """Heavy-tail Student-t BOCPD fed by causal GARCH(1,1) standardized residuals."""

    def __init__(self, config: ResidualizedGarchBOCPDConfig | None = None) -> None:
        self._config: ResidualizedGarchBOCPDConfig = config or ResidualizedGarchBOCPDConfig()
        self._sigma_sq: float = self._config.init_variance
        self._log_probs: list[float] = [0.0]
        self._params: list[tuple[float, float, float, float]] = [
            (
                self._config.prior_mu,
                self._config.prior_kappa,
                self._config.prior_alpha,
                self._config.prior_beta,
            )
        ]

    def update(self, raw_return: float) -> BOCPDState:
        """Process one causal bar return and update posterior run-length probabilities."""
        if not math.isfinite(raw_return):
            raise ValueError(f"raw_return must be finite, got {raw_return!r}.")

        cond_vol = math.sqrt(self._sigma_sq)
        z_t = raw_return / cond_vol

        # Advance conditional variance causally for the NEXT bar
        next_var = (
            self._config.garch_omega
            + (self._config.garch_alpha * raw_return * raw_return)
            + (self._config.garch_beta * self._sigma_sq)
        )
        self._sigma_sq = max(1e-10, next_var)

        log_h = math.log(self._config.hazard_rate)
        log_1mh = math.log(1.0 - self._config.hazard_rate)

        growth_log_probs: list[float] = []
        cp_log_terms: list[float] = []
        updated_params: list[tuple[float, float, float, float]] = [
            (
                self._config.prior_mu,
                self._config.prior_kappa,
                self._config.prior_alpha,
                self._config.prior_beta,
            )
        ]

        for log_p, (mu, kappa, alpha, beta) in zip(self._log_probs, self._params, strict=True):
            log_pred = _student_t_log_pdf(z_t, mu, kappa, alpha, beta)
            base = log_p + log_pred
            growth_log_probs.append(base + log_1mh)
            cp_log_terms.append(base + log_h)

            k_new = kappa + 1.0
            mu_new = (kappa * mu + z_t) / k_new
            a_new = alpha + 0.5
            diff = z_t - mu
            b_new = beta + (kappa * diff * diff) / (2.0 * k_new)
            updated_params.append((mu_new, k_new, a_new, b_new))

        max_cp = max(cp_log_terms)
        log_cp_mass = max_cp + math.log(sum(math.exp(t - max_cp) for t in cp_log_terms))

        all_log_probs = [log_cp_mass, *growth_log_probs]
        max_len = self._config.max_run_length + 1
        if len(all_log_probs) > max_len:
            all_log_probs = all_log_probs[:max_len]
            updated_params = updated_params[:max_len]

        max_all = max(all_log_probs)
        log_norm = max_all + math.log(sum(math.exp(lp - max_all) for lp in all_log_probs))
        self._log_probs = [lp - log_norm for lp in all_log_probs]
        self._params = updated_params

        probs = [math.exp(lp) for lp in self._log_probs]
        cp_prob = min(1.0, max(0.0, probs[0]))
        horizon = min(len(probs) - 1, self._config.short_run_horizon)
        short_run_prob = min(1.0, max(0.0, sum(probs[: horizon + 1])))
        map_run = max(range(len(probs)), key=probs.__getitem__)
        break_detected = short_run_prob >= self._config.break_prob_threshold

        return BOCPDState(
            conditional_vol=cond_vol,
            standardized_residual=z_t,
            changepoint_prob=cp_prob,
            short_run_prob=short_run_prob,
            map_run_length=map_run,
            break_detected=break_detected,
            recommended_risk_multiplier=Decimal("0.5") if break_detected else Decimal(1),
        )


class DownsideBrakeConfig(BaseModel):
    """Configuration for slow one-sided downside conformal break-rate throttling."""

    model_config = ConfigDict(frozen=True)

    target_alpha: float = Field(default=0.05, gt=0.0, lt=0.5)
    min_calibration_samples: int = Field(default=20, ge=5)
    breach_eval_window: int = Field(default=40, ge=10)
    excess_tolerance: float = Field(default=0.02, ge=0.0, lt=0.5)


class DownsideBrakeState(BaseModel):
    """Output state strictly throttling risk downward (never boosts leverage)."""

    model_config = ConfigDict(frozen=True)

    samples_seen: int
    predicted_downside_quantile: float | None
    breached_this_step: bool
    rolling_breach_rate: float | None
    recommended_risk_multiplier: Decimal = Field(..., gt=Decimal(0), le=Decimal(1))
    reason: str


class DownsideConformalBrake:
    """Slow one-sided downside conformal break-rate dial (book-level drawdown brake)."""

    def __init__(self, config: DownsideBrakeConfig | None = None) -> None:
        self._config: DownsideBrakeConfig = config or DownsideBrakeConfig()
        self._history: list[float] = []
        self._breaches: deque[int] = deque(maxlen=self._config.breach_eval_window)

    def _expanding_quantile(self, alpha: float) -> float:
        ordered = sorted(self._history)
        pos = max(0, min(len(ordered) - 1, math.floor(alpha * (len(ordered) - 1))))
        return ordered[pos]

    def update(self, realized_return: float) -> DownsideBrakeState:
        if not math.isfinite(realized_return):
            raise ValueError(f"realized_return must be finite, got {realized_return!r}.")

        if len(self._history) < self._config.min_calibration_samples:
            self._history.append(realized_return)
            return DownsideBrakeState(
                samples_seen=len(self._history),
                predicted_downside_quantile=None,
                breached_this_step=False,
                rolling_breach_rate=None,
                recommended_risk_multiplier=Decimal(1),
                reason="calibrating expanding downside quantile",
            )

        q_alpha = self._expanding_quantile(self._config.target_alpha)
        breached = realized_return < q_alpha
        self._breaches.append(1 if breached else 0)
        self._history.append(realized_return)

        breach_rate = sum(self._breaches) / float(len(self._breaches))
        excess = breach_rate - self._config.target_alpha
        tol = self._config.excess_tolerance

        if len(self._breaches) < min(10, self._config.breach_eval_window) or excess <= tol:
            mult = Decimal(1)
            reason = f"downside breach rate normal ({breach_rate:.2%})"
        elif excess <= tol * 2.5:
            mult = Decimal("0.75")
            reason = f"downside breaches elevated ({breach_rate:.2%}); throttling to 0.75"
        elif excess <= tol * 5.0:
            mult = Decimal("0.50")
            reason = f"downside breaches high ({breach_rate:.2%}); throttling to 0.50"
        else:
            mult = Decimal("0.25")
            reason = f"downside breaches severe ({breach_rate:.2%}); throttling to 0.25"

        return DownsideBrakeState(
            samples_seen=len(self._history),
            predicted_downside_quantile=q_alpha,
            breached_this_step=breached,
            rolling_breach_rate=breach_rate,
            recommended_risk_multiplier=mult,
            reason=reason,
        )