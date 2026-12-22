import math
from collections import deque
from collections.abc import Mapping, Sequence
from decimal import Decimal

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, model_validator


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        exp_neg = math.exp(-min(z, 60.0))
        return 1.0 / (1.0 + exp_neg)
    exp_pos = math.exp(max(z, -60.0))
    return exp_pos / (1.0 + exp_pos)


def _project_bounded_simplex(
    values: Sequence[float],
    min_w: float,
    max_w: float,
) -> list[float]:
    """Exact Euclidean projection onto {w : sum(w) = 1, min_w <= w_i <= max_w}."""
    lo = min(min_w - v for v in values) - 1.0
    hi = max(max_w - v for v in values) + 1.0
    for _ in range(70):
        mid = 0.5 * (lo + hi)
        s = sum(min(max_w, max(min_w, v + mid)) for v in values)
        if s < 1.0:
            lo = mid
        else:
            hi = mid
    shift = 0.5 * (lo + hi)
    return [min(max_w, max(min_w, v + shift)) for v in values]


class HedgeConfig(BaseModel):
    """Configuration for slow exponentially-weighted online expert blending."""

    model_config = ConfigDict(frozen=True)

    expert_names: tuple[str, ...] = Field(..., min_length=2)
    learning_rate: float = Field(default=0.05, gt=0.0, le=1.0)
    min_weight: float = Field(default=0.05, ge=0.0, lt=1.0)
    max_weight: float = Field(default=0.70, gt=0.0, le=1.0)

    @model_validator(mode="after")
    def _validate_simplex_feasibility(self) -> "HedgeConfig":
        n = len(set(self.expert_names))
        if n != len(self.expert_names):
            raise ValueError("expert_names must be unique.")
        if self.min_weight > self.max_weight:
            raise ValueError("min_weight must be <= max_weight.")
        if self.min_weight * n > 1.0 + 1e-12:
            raise ValueError("min_weight * num_experts cannot exceed 1.0.")
        if self.max_weight * n < 1.0 - 1e-12:
            raise ValueError("max_weight * num_experts must be >= 1.0.")
        return self


class EnsembleWeightSnapshot(BaseModel):
    """Snapshot of current bounded online expert weights."""

    model_config = ConfigDict(frozen=True)

    updates_count: int
    weights: dict[str, float]


class HedgeOnlineEnsemble:
    """Slow Hedge / Vovk online aggregation replacing brittle hard regime switching."""

    def __init__(self, config: HedgeConfig) -> None:
        self._config = config
        self._names = list(config.expert_names)
        n = len(self._names)
        self._log_weights: list[float] = [0.0] * n
        self._weights: list[float] = [1.0 / float(n)] * n
        self._updates = 0

    @property
    def weights(self) -> dict[str, float]:
        return dict(zip(self._names, self._weights, strict=True))

    def snapshot(self) -> EnsembleWeightSnapshot:
        return EnsembleWeightSnapshot(updates_count=self._updates, weights=self.weights)

    def update(self, losses: Mapping[str, float]) -> dict[str, float]:
        """Update expert weights using bounded realized losses (lower loss gains weight)."""
        eta = self._config.learning_rate
        for idx, name in enumerate(self._names):
            if name not in losses:
                raise ValueError(f"Missing loss value for expert '{name}'.")
            loss = losses[name]
            if not math.isfinite(loss):
                raise ValueError(f"Non-finite loss for expert '{name}': {loss!r}.")
            self._log_weights[idx] -= eta * loss

        max_lw = max(self._log_weights)
        self._log_weights = [lw - max_lw for lw in self._log_weights]
        raw_exp = [math.exp(max(lw, -60.0)) for lw in self._log_weights]
        exp_sum = sum(raw_exp)
        norm = [v / exp_sum for v in raw_exp]
        self._weights = _project_bounded_simplex(
            norm,
            self._config.min_weight,
            self._config.max_weight,
        )
        self._updates += 1
        return self.weights

    def combine(self, signals: Mapping[str, float]) -> float:
        """Compute weighted blend of expert signal scores."""
        total = 0.0
        for name, weight in zip(self._names, self._weights, strict=True):
            if name not in signals:
                raise ValueError(f"Missing signal value for expert '{name}'.")
            sig = signals[name]
            if not math.isfinite(sig):
                raise ValueError(f"Non-finite signal for expert '{name}': {sig!r}.")
            total += weight * sig
        return total


class RidgeLogitParams(BaseModel):
    """Serializable fitted parameters for causal Ridge Logistic Regression."""

    model_config = ConfigDict(frozen=True)

    feature_count: int = Field(..., ge=1)
    means: tuple[float, ...]
    stds: tuple[float, ...]
    weights: tuple[float, ...]
    intercept: float
    l2_penalty: float


class RidgeLogitMetaLabeler:
    """L2-regularized logistic regression solved via IRLS (zero sklearn dependency)."""

    def __init__(
        self,
        *,
        l2_penalty: float = 1.0,
        max_iter: int = 25,
        tol: float = 1e-6,
    ) -> None:
        if l2_penalty <= 0.0:
            raise ValueError("l2_penalty must be > 0.")
        self._l2_penalty = l2_penalty
        self._max_iter = max_iter
        self._tol = tol
        self._params: RidgeLogitParams | None = None

    @property
    def params(self) -> RidgeLogitParams | None:
        return self._params

    def fit(
        self,
        features: Sequence[Sequence[float]],
        labels: Sequence[int],
        *,
        sample_weights: Sequence[float] | None = None,
    ) -> RidgeLogitParams:
        """Fit binary model strictly on training fold with optional uniqueness weights."""
        n = len(features)
        if n < 4 or len(labels) != n:
            raise ValueError("Need at least 4 samples with matching feature/label lengths.")
        p = len(features[0])
        if p < 1 or any(len(row) != p for row in features):
            raise ValueError("All feature rows must share identical non-zero length.")
        if any(y not in (0, 1) for y in labels):
            raise ValueError("Labels must be strictly binary (0 or 1).")

        x_raw: NDArray[np.float64] = np.asarray(features, dtype=np.float64)
        y: NDArray[np.float64] = np.asarray(labels, dtype=np.float64)
        if not bool(np.all(np.isfinite(x_raw))):
            raise ValueError("Feature matrix contains non-finite values.")

        if sample_weights is not None:
            if len(sample_weights) != n:
                raise ValueError("sample_weights length must match number of samples.")
            sw: NDArray[np.float64] = np.asarray(sample_weights, dtype=np.float64)
            if not bool(np.all(np.isfinite(sw))) or float(np.min(sw)) <= 0.0:
                raise ValueError("sample_weights must be strictly positive finite values.")
        else:
            sw = np.ones(n, dtype=np.float64)

        means: NDArray[np.float64] = np.mean(x_raw, axis=0)
        raw_stds: NDArray[np.float64] = np.std(x_raw, axis=0)
        stds: NDArray[np.float64] = np.where(raw_stds > 1e-12, raw_stds, 1.0)
        x_std: NDArray[np.float64] = (x_raw - means) / stds

        # Augment intercept column (column 0 unpenalized)
        design: NDArray[np.float64] = np.hstack([np.ones((n, 1), dtype=np.float64), x_std])
        beta: NDArray[np.float64] = np.zeros(p + 1, dtype=np.float64)
        reg: NDArray[np.float64] = np.diag([0.0, *([self._l2_penalty] * p)])

        for _ in range(self._max_iter):
            logits: NDArray[np.float64] = np.clip(design @ beta, -60.0, 60.0)
            probs: NDArray[np.float64] = 1.0 / (1.0 + np.exp(-logits))
            hess_w: NDArray[np.float64] = sw * np.maximum(probs * (1.0 - probs), 1e-8)

            grad: NDArray[np.float64] = (design.T @ (sw * (probs - y))) + (reg @ beta)
            hess: NDArray[np.float64] = (design.T * hess_w) @ design + reg + (
                np.eye(p + 1, dtype=np.float64) * 1e-6
            )
            step: NDArray[np.float64] = np.asarray(np.linalg.solve(hess, grad), dtype=np.float64)
            beta = beta - step
            if float(np.max(np.abs(step))) < self._tol:
                break

        fitted = RidgeLogitParams(
            feature_count=p,
            means=tuple(float(v) for v in means),
            stds=tuple(float(v) for v in stds),
            weights=tuple(float(v) for v in beta[1:]),
            intercept=float(beta[0]),
            l2_penalty=self._l2_penalty,
        )
        self._params = fitted
        return fitted

    def predict_proba(self, feature_row: Sequence[float]) -> float:
        """Return calibrated probability in [1e-6, 1 - 1e-6]."""
        if self._params is None:
            raise RuntimeError("RidgeLogitMetaLabeler must be fitted before prediction.")
        if len(feature_row) != self._params.feature_count:
            raise ValueError(
                f"Expected {self._params.feature_count} features, got {len(feature_row)}."
            )
        z = self._params.intercept
        for val, mean, std, weight in zip(
            feature_row,
            self._params.means,
            self._params.stds,
            self._params.weights,
            strict=True,
        ):
            if not math.isfinite(val):
                raise ValueError(f"Non-finite feature value: {val!r}.")
            z += weight * ((val - mean) / std)
        prob = _sigmoid(z)
        return min(1.0 - 1e-6, max(1e-6, prob))


class BrierGuardState(BaseModel):
    """Rolling calibration health snapshot for live meta-labeler fallback."""

    model_config = ConfigDict(frozen=True)

    samples_in_window: int
    brier_score: float | None
    max_brier_score: float
    fallback_active: bool


class BrierCalibrationGuard:
    """Monitors rolling Brier score and trips auto-fallback when model calibration decays."""

    def __init__(
        self,
        *,
        window_size: int = 50,
        min_samples: int = 20,
        max_brier_score: float = 0.24,
    ) -> None:
        if window_size < 5 or min_samples < 1 or min_samples > window_size:
            raise ValueError("Invalid window_size / min_samples configuration.")
        if not (0.0 < max_brier_score < 1.0):
            raise ValueError("max_brier_score must be within (0, 1).")
        self._min_samples = min_samples
        self._max_brier_score = max_brier_score
        self._squared_errors: deque[float] = deque(maxlen=window_size)

    def record(self, predicted_prob: float, outcome: int) -> BrierGuardState:
        if not math.isfinite(predicted_prob) or not (0.0 <= predicted_prob <= 1.0):
            raise ValueError("predicted_prob must be finite and within [0, 1].")
        if outcome not in (0, 1):
            raise ValueError("outcome must be strictly 0 or 1.")
        err = predicted_prob - float(outcome)
        self._squared_errors.append(err * err)
        return self.state()

    def state(self) -> BrierGuardState:
        count = len(self._squared_errors)
        if count < self._min_samples:
            return BrierGuardState(
                samples_in_window=count,
                brier_score=None,
                max_brier_score=self._max_brier_score,
                fallback_active=False,
            )
        brier = sum(self._squared_errors) / float(count)
        return BrierGuardState(
            samples_in_window=count,
            brier_score=brier,
            max_brier_score=self._max_brier_score,
            fallback_active=brier > self._max_brier_score,
        )


class MetaGateDecision(BaseModel):
    """Execution-aware expected-value gate output for a candidate signal."""

    model_config = ConfigDict(frozen=True)

    approved: bool
    used_fallback: bool
    p_fill: Decimal
    p_net_win: Decimal
    expected_value_usdt: Decimal
    recommended_risk_multiplier: Decimal = Field(..., ge=Decimal(0), le=Decimal(1))
    reason: str


class FillCostAwareMetaGate:
    """Combines P(fill) and P(net_win) into an EV gate with Brier-drift auto-fallback."""

    def __init__(
        self,
        *,
        min_expected_value_usdt: Decimal = Decimal(0),
        min_net_win_prob: Decimal = Decimal("0.40"),
        fallback_risk_multiplier: Decimal = Decimal("0.50"),
    ) -> None:
        self._min_ev = min_expected_value_usdt
        self._min_win_prob = min_net_win_prob
        self._fallback_mult = fallback_risk_multiplier

    def evaluate(
        self,
        *,
        p_fill: float,
        p_net_win: float,
        avg_net_win_usdt: Decimal,
        avg_net_loss_usdt: Decimal,
        brier_guard: BrierCalibrationGuard | None = None,
    ) -> MetaGateDecision:
        if avg_net_win_usdt <= Decimal(0) or avg_net_loss_usdt <= Decimal(0):
            raise ValueError("avg_net_win_usdt and avg_net_loss_usdt must be > 0.")

        p_fill_d = Decimal(str(round(min(1.0, max(0.0, p_fill)), 6)))
        p_win_d = Decimal(str(round(min(1.0, max(0.0, p_net_win)), 6)))
        ev_when_filled = (p_win_d * avg_net_win_usdt) - ((Decimal(1) - p_win_d) * avg_net_loss_usdt)
        expected_ev = p_fill_d * ev_when_filled

        if brier_guard is not None and brier_guard.state().fallback_active:
            brier_val = brier_guard.state().brier_score
            return MetaGateDecision(
                approved=True,
                used_fallback=True,
                p_fill=p_fill_d,
                p_net_win=p_win_d,
                expected_value_usdt=expected_ev,
                recommended_risk_multiplier=self._fallback_mult,
                reason=(
                    f"Calibration drift fallback active (Brier={brier_val:.4f}); "
                    f"using conservative multiplier {self._fallback_mult}."
                ),
            )

        if p_win_d < self._min_win_prob:
            return MetaGateDecision(
                approved=False,
                used_fallback=False,
                p_fill=p_fill_d,
                p_net_win=p_win_d,
                expected_value_usdt=expected_ev,
                recommended_risk_multiplier=Decimal(0),
                reason=f"P(net_win)={p_win_d} < minimum {self._min_win_prob}.",
            )

        if expected_ev <= self._min_ev:
            return MetaGateDecision(
                approved=False,
                used_fallback=False,
                p_fill=p_fill_d,
                p_net_win=p_win_d,
                expected_value_usdt=expected_ev,
                recommended_risk_multiplier=Decimal(0),
                reason=f"Expected value ({expected_ev:.4f} USDT) <= threshold ({self._min_ev}).",
            )

        edge_scale = min(Decimal(1), max(Decimal("0.25"), (p_win_d - Decimal("0.35")) * Decimal(2)))
        return MetaGateDecision(
            approved=True,
            used_fallback=False,
            p_fill=p_fill_d,
            p_net_win=p_win_d,
            expected_value_usdt=expected_ev,
            recommended_risk_multiplier=edge_scale,
            reason=f"EV approved ({expected_ev:.4f} USDT, P_fill={p_fill_d}, P_win={p_win_d}).",
        )