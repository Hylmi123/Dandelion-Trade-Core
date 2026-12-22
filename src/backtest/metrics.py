import math
import random
from collections.abc import Sequence
from decimal import Decimal
from statistics import NormalDist

from pydantic import BaseModel, ConfigDict, Field

from src.backtest.models import (
    BacktestMetrics,
    CostStressTierResult,
    SimulatedTradeRecord,
)

_EULER_GAMMA = 0.5772156649015329
_BPS_DIVISOR = Decimal(10_000)
_STD_NORMAL = NormalDist()


class CostStressTierSpec(BaseModel):
    """Friction scenario applied during cost-stress ladder evaluation."""

    model_config = ConfigDict(frozen=True)

    tier_name: str = Field(..., min_length=1)
    round_trip_fee_bps: Decimal = Field(..., ge=Decimal(0))
    slippage_bps: Decimal = Field(..., ge=Decimal(0))


DEFAULT_COST_STRESS_TIERS: tuple[CostStressTierSpec, ...] = (
    CostStressTierSpec(tier_name="OPTIMISTIC", round_trip_fee_bps=Decimal(4), slippage_bps=Decimal(1)),
    CostStressTierSpec(tier_name="STANDARD", round_trip_fee_bps=Decimal(7), slippage_bps=Decimal(3)),
    CostStressTierSpec(tier_name="STRESSED", round_trip_fee_bps=Decimal(12), slippage_bps=Decimal(6)),
    CostStressTierSpec(tier_name="EXTREME", round_trip_fee_bps=Decimal(20), slippage_bps=Decimal(15)),
)


class PlaceboTestResult(BaseModel):
    """Circular-shift permutation test comparing true signal against shifted null."""

    model_config = ConfigDict(frozen=True)

    observed_total_return: Decimal
    placebo_mean_return: Decimal
    placebo_p95_return: Decimal
    num_permutations: int = Field(..., ge=1)
    p_value: Decimal = Field(..., ge=Decimal(0), le=Decimal(1))
    passed: bool


def _to_decimal_safe(value: float, places: int = 8) -> Decimal | None:
    if not math.isfinite(value):
        return None
    return Decimal(str(round(value, places)))


def _mean_and_std(values: Sequence[float]) -> tuple[float, float] | None:
    if len(values) < 2 or not all(math.isfinite(v) for v in values):
        return None
    min_v = min(values)
    max_v = max(values)
    if min_v == max_v or math.isclose(min_v, max_v, rel_tol=1e-9, abs_tol=1e-12):
        return None
    n = float(len(values))
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / (n - 1.0)
    if var <= 1e-18:
        return None
    return mean, math.sqrt(var)


def _compute_sharpe(returns: Sequence[float], periods_per_year: float) -> Decimal | None:
    stats = _mean_and_std(returns)
    if stats is None:
        return None
    mean, std = stats
    return _to_decimal_safe((mean / std) * math.sqrt(periods_per_year), places=6)


def _compute_sortino(returns: Sequence[float], periods_per_year: float) -> Decimal | None:
    if len(returns) < 2 or not all(math.isfinite(v) for v in returns):
        return None
    downside = [v for v in returns if v < 0.0]
    if not downside:
        return None
    down_var = sum(v * v for v in downside) / float(len(returns))
    if down_var <= 1e-18:
        return None
    mean = sum(returns) / float(len(returns))
    down_std = math.sqrt(down_var)
    return _to_decimal_safe((mean / down_std) * math.sqrt(periods_per_year), places=6)


def _compute_drawdown_from_pnls(
    initial_equity: Decimal,
    pnls: Sequence[Decimal],
) -> tuple[Decimal, Decimal]:
    equity = initial_equity
    peak = initial_equity
    max_dd_usdt = Decimal(0)
    max_dd_pct = Decimal(0)
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        dd_usdt = peak - equity
        max_dd_usdt = max(max_dd_usdt, dd_usdt)
        if peak > Decimal(0):
            dd_pct = (dd_usdt / peak) * Decimal(100)
            max_dd_pct = max(max_dd_pct, dd_pct)
    return max_dd_usdt, min(Decimal(100), max_dd_pct)


def compute_backtest_metrics(
    trades: Sequence[SimulatedTradeRecord],
    *,
    initial_equity_usdt: Decimal,
    bars_processed: int = 0,
    bars_in_position: int = 0,
    bar_returns: Sequence[float] | None = None,
    periods_per_year: float = 365.0,
) -> BacktestMetrics:
    """Compute institutional performance diagnostics from simulated trades and equity returns."""
    if initial_equity_usdt <= Decimal(0):
        raise ValueError(f"initial_equity_usdt must be > 0, got {initial_equity_usdt!r}.")
    if periods_per_year <= 0.0 or not math.isfinite(periods_per_year):
        raise ValueError(f"periods_per_year must be positive finite, got {periods_per_year!r}.")

    pnls = [t.net_pnl_usdt for t in trades]
    net_profit = sum(pnls, Decimal(0))
    final_equity = initial_equity_usdt + net_profit
    net_return_pct = (net_profit / initial_equity_usdt) * Decimal(100)

    total_trades = len(trades)
    winning_trades = sum(1 for t in trades if t.net_pnl_usdt > Decimal(0))
    losing_trades = sum(1 for t in trades if t.net_pnl_usdt < Decimal(0))
    win_rate_pct = (
        (Decimal(winning_trades) / Decimal(total_trades)) * Decimal(100)
        if total_trades > 0
        else Decimal(0)
    )

    gross_wins = sum((t.net_pnl_usdt for t in trades if t.net_pnl_usdt > Decimal(0)), Decimal(0))
    gross_losses = abs(
        sum((t.net_pnl_usdt for t in trades if t.net_pnl_usdt < Decimal(0)), Decimal(0))
    )
    profit_factor = gross_wins / gross_losses if gross_losses > Decimal(0) else None

    max_dd_usdt, max_dd_pct = _compute_drawdown_from_pnls(initial_equity_usdt, pnls)

    total_fees = sum((t.total_fee_usdt for t in trades), Decimal(0))
    total_funding = sum((t.total_funding_usdt for t in trades), Decimal(0))
    avg_r = (
        sum((t.realized_r for t in trades), Decimal(0)) / Decimal(total_trades)
        if total_trades > 0
        else Decimal(0)
    )

    if bar_returns is not None:
        return_series = list(bar_returns)
    else:
        return_series = []
        running_eq = float(initial_equity_usdt)
        for pnl in pnls:
            if running_eq <= 0.0:
                break
            ret = float(pnl) / running_eq
            return_series.append(ret)
            running_eq += float(pnl)

    sharpe = _compute_sharpe(return_series, periods_per_year)
    sortino = _compute_sortino(return_series, periods_per_year)
    calmar = net_return_pct / max_dd_pct if max_dd_pct > Decimal(0) else None

    exposure_pct = (
        min(Decimal(100), (Decimal(bars_in_position) / Decimal(bars_processed)) * Decimal(100))
        if bars_processed > 0
        else Decimal(0)
    )

    return BacktestMetrics(
        initial_equity_usdt=initial_equity_usdt,
        final_equity_usdt=final_equity,
        net_profit_usdt=net_profit,
        net_return_pct=net_return_pct,
        total_trades=total_trades,
        winning_trades=winning_trades,
        losing_trades=losing_trades,
        win_rate_pct=win_rate_pct,
        profit_factor=profit_factor,
        annualized_sharpe=sharpe,
        annualized_sortino=sortino,
        calmar_ratio=calmar,
        max_drawdown_pct=max_dd_pct,
        max_drawdown_usdt=max_dd_usdt,
        total_fees_paid_usdt=total_fees,
        total_funding_paid_usdt=total_funding,
        average_trade_r=avg_r,
        exposure_pct=exposure_pct,
    )


def compute_deflated_sharpe_ratio(
    returns: Sequence[float],
    *,
    num_trials: int = 1,
    benchmark_sharpe_variance: float | None = None,
) -> Decimal | None:
    """Compute Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio probability in [0, 1]."""
    if num_trials < 1:
        raise ValueError(f"num_trials must be >= 1, got {num_trials}.")
    t_len = len(returns)
    if t_len < 4:
        return None
    stats = _mean_and_std(returns)
    if stats is None:
        return None
    mean, std = stats
    sr_hat = mean / std

    # Sample skewness (gamma_3) and Pearson kurtosis (gamma_4; normal = 3.0)
    n_f = float(t_len)
    m3 = sum(((r - mean) / std) ** 3 for r in returns) / n_f
    m4 = sum(((r - mean) / std) ** 4 for r in returns) / n_f

    if num_trials == 1:
        sr_star = 0.0
    else:
        trial_var = (
            benchmark_sharpe_variance
            if benchmark_sharpe_variance is not None and benchmark_sharpe_variance > 0.0
            else 1.0 / (n_f - 1.0)
        )
        inv_1 = _STD_NORMAL.inv_cdf(1.0 - (1.0 / float(num_trials)))
        inv_2 = _STD_NORMAL.inv_cdf(1.0 - (1.0 / (float(num_trials) * math.e)))
        sr_star = math.sqrt(trial_var) * (
            ((1.0 - _EULER_GAMMA) * inv_1) + (_EULER_GAMMA * inv_2)
        )

    denom_sq = 1.0 - (m3 * sr_hat) + (((m4 - 1.0) / 4.0) * (sr_hat * sr_hat))
    if denom_sq <= 1e-12:
        return None

    z_score = ((sr_hat - sr_star) * math.sqrt(n_f - 1.0)) / math.sqrt(denom_sq)
    prob = min(1.0, max(0.0, _STD_NORMAL.cdf(z_score)))
    return _to_decimal_safe(prob, places=6)


def evaluate_cost_stress_ladder(
    trades: Sequence[SimulatedTradeRecord],
    *,
    initial_equity_usdt: Decimal,
    tiers: Sequence[CostStressTierSpec] = DEFAULT_COST_STRESS_TIERS,
    periods_per_year: float = 365.0,
) -> tuple[CostStressTierResult, ...]:
    """Re-price executed trades across progressively harsher fee and slippage scenarios."""
    if initial_equity_usdt <= Decimal(0):
        raise ValueError("initial_equity_usdt must be > 0.")

    results: list[CostStressTierResult] = []
    for tier in tiers:
        rt_fee_rate = tier.round_trip_fee_bps / _BPS_DIVISOR
        leg_slip_rate = tier.slippage_bps / _BPS_DIVISOR
        stressed_pnls: list[Decimal] = []
        returns_f: list[float] = []
        running_eq = float(initial_equity_usdt)

        for trade in trades:
            avg_notional = ((trade.entry_price + trade.exit_price) / Decimal(2)) * trade.quantity
            stressed_fee = avg_notional * rt_fee_rate
            stressed_slip = avg_notional * Decimal(2) * leg_slip_rate
            stressed_pnl = (
                trade.gross_pnl_usdt - trade.total_funding_usdt - stressed_fee - stressed_slip
            )
            stressed_pnls.append(stressed_pnl)
            if running_eq > 0.0:
                returns_f.append(float(stressed_pnl) / running_eq)
                running_eq += float(stressed_pnl)

        net_profit = sum(stressed_pnls, Decimal(0))
        _, max_dd_pct = _compute_drawdown_from_pnls(initial_equity_usdt, stressed_pnls)
        sharpe = _compute_sharpe(returns_f, periods_per_year)
        results.append(
            CostStressTierResult(
                tier_name=tier.tier_name,
                round_trip_fee_bps=tier.round_trip_fee_bps,
                slippage_bps=tier.slippage_bps,
                net_profit_usdt=net_profit,
                annualized_sharpe=sharpe,
                max_drawdown_pct=max_dd_pct,
                profitable=net_profit > Decimal(0),
            )
        )
    return tuple(results)


def run_circular_shift_placebo(
    bar_returns: Sequence[float],
    signal_positions: Sequence[float],
    *,
    num_permutations: int = 200,
    min_shift: int = 1,
    seed: int = 42,
) -> PlaceboTestResult:
    """Compare signal return against circularly time-shifted placebo permutations."""
    n = len(bar_returns)
    if n < 4 or len(signal_positions) != n:
        raise ValueError("bar_returns and signal_positions must share length >= 4.")
    if num_permutations < 1:
        raise ValueError("num_permutations must be >= 1.")
    if min_shift < 1 or min_shift >= n:
        raise ValueError(f"min_shift must be within [1, {n - 1}], got {min_shift}.")

    observed = sum(bar_returns[i] * signal_positions[i] for i in range(n))
    rng = random.Random(seed)
    placebo_scores: list[float] = []
    ge_count = 0

    for _ in range(num_permutations):
        shift = rng.randint(min_shift, n - 1)
        score = sum(bar_returns[i] * signal_positions[(i - shift) % n] for i in range(n))
        placebo_scores.append(score)
        if score >= observed:
            ge_count += 1

    placebo_scores.sort()
    p_val = (1.0 + float(ge_count)) / (1.0 + float(num_permutations))
    mean_p = sum(placebo_scores) / float(len(placebo_scores))
    p95_idx = min(len(placebo_scores) - 1, math.floor(0.95 * (len(placebo_scores) - 1)))

    return PlaceboTestResult(
        observed_total_return=_to_decimal_safe(observed, places=8) or Decimal(0),
        placebo_mean_return=_to_decimal_safe(mean_p, places=8) or Decimal(0),
        placebo_p95_return=_to_decimal_safe(placebo_scores[p95_idx], places=8) or Decimal(0),
        num_permutations=num_permutations,
        p_value=_to_decimal_safe(p_val, places=6) or Decimal(1),
        passed=p_val < 0.05,
    )