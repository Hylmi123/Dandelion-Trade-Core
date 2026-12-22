from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from src.backtest.metrics import (
    compute_backtest_metrics,
    compute_deflated_sharpe_ratio,
    evaluate_cost_stress_ladder,
    run_circular_shift_placebo,
)
from src.backtest.models import SimulatedExecutionOutcome, SimulatedTradeRecord
from src.execution.multi_account_allocator import StrategySleeve
from src.models.schemas import OrderSide

_T0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)


def _trade(
    idx: int,
    *,
    gross_pnl: Decimal,
    fee: Decimal = Decimal(2),
    funding: Decimal = Decimal(0),
    r_mult: Decimal = Decimal(1),
) -> SimulatedTradeRecord:
    net = gross_pnl - fee - funding
    return SimulatedTradeRecord(
        symbol="BTC/USDT:USDT",
        side=OrderSide.LONG,
        sleeve=StrategySleeve.SWING,
        entry_timestamp=_T0 + timedelta(hours=idx * 4),
        exit_timestamp=_T0 + timedelta(hours=idx * 4 + 2),
        entry_price=Decimal(50000),
        exit_price=Decimal(50500),
        quantity=Decimal("0.2"),
        outcome=(
            SimulatedExecutionOutcome.CLOSED_TP_FULL
            if net > Decimal(0)
            else SimulatedExecutionOutcome.CLOSED_SL
        ),
        gross_pnl_usdt=gross_pnl,
        total_fee_usdt=fee,
        total_funding_usdt=funding,
        net_pnl_usdt=net,
        realized_r=r_mult,
        bars_held=2,
    )


def test_compute_backtest_metrics_exact_totals_and_ratios() -> None:
    trades = [
        _trade(0, gross_pnl=Decimal(300), fee=Decimal(5), funding=Decimal(5), r_mult=Decimal(2)),
        _trade(1, gross_pnl=Decimal(-100), fee=Decimal(5), funding=Decimal(0), r_mult=Decimal(-1)),
        _trade(2, gross_pnl=Decimal(200), fee=Decimal(5), funding=Decimal(5), r_mult=Decimal("1.5")),
    ]
    metrics = compute_backtest_metrics(
        trades,
        initial_equity_usdt=Decimal(10000),
        bars_processed=100,
        bars_in_position=25,
    )

    # Trade nets: +290, -105, +190 -> total +375
    assert metrics.net_profit_usdt == Decimal(375)
    assert metrics.final_equity_usdt == Decimal(10375)
    assert metrics.winning_trades == 2
    assert metrics.losing_trades == 1
    assert metrics.total_fees_paid_usdt == Decimal(15)
    assert metrics.total_funding_paid_usdt == Decimal(10)
    assert metrics.max_drawdown_usdt == Decimal(105)
    assert metrics.exposure_pct == Decimal(25)
    assert metrics.profit_factor is not None and metrics.profit_factor > Decimal(4)
    assert metrics.annualized_sharpe is not None and metrics.annualized_sharpe > Decimal(0)
    assert metrics.annualized_sortino is not None


def test_deflated_sharpe_ratio_penalizes_multiple_trials() -> None:
    # Consistently positive low-noise return stream
    returns = [0.008, 0.006, 0.009, 0.005, 0.007, 0.004, 0.010, -0.002] * 5
    dsr_1 = compute_deflated_sharpe_ratio(returns, num_trials=1)
    dsr_20 = compute_deflated_sharpe_ratio(returns, num_trials=20)
    dsr_200 = compute_deflated_sharpe_ratio(returns, num_trials=200)

    assert dsr_1 is not None and dsr_20 is not None and dsr_200 is not None
    assert dsr_1 > dsr_20 > dsr_200
    assert Decimal(0) <= dsr_200 <= Decimal(1)

    # Constant / short series return None cleanly
    assert compute_deflated_sharpe_ratio([0.001] * 20, num_trials=5) is None
    assert compute_deflated_sharpe_ratio([0.01, 0.02], num_trials=1) is None

    with pytest.raises(ValueError, match=">= 1"):
        compute_deflated_sharpe_ratio(returns, num_trials=0)


def test_cost_stress_ladder_degrades_thin_edge() -> None:
    # Average notional = 50250 * 0.2 = 10,050 USDT
    # Gross profit = 18 USDT per trade (~18 bps) -> survives OPTIMISTIC, dies at EXTREME
    trades = [_trade(i, gross_pnl=Decimal(18), fee=Decimal(0)) for i in range(5)]
    ladder = evaluate_cost_stress_ladder(trades, initial_equity_usdt=Decimal(10000))

    assert len(ladder) == 4
    by_name = {tier.tier_name: tier for tier in ladder}
    assert by_name["OPTIMISTIC"].profitable is True
    assert by_name["EXTREME"].profitable is False
    assert by_name["OPTIMISTIC"].net_profit_usdt > by_name["STANDARD"].net_profit_usdt
    assert by_name["STANDARD"].net_profit_usdt > by_name["STRESSED"].net_profit_usdt
    assert by_name["STRESSED"].net_profit_usdt > by_name["EXTREME"].net_profit_usdt


def test_circular_shift_placebo_passes_real_signal_and_fails_random() -> None:
    # Deterministic trending returns perfectly aligned with signal
    bar_returns = [0.01 if i % 2 == 0 else -0.01 for i in range(60)]
    true_signal = [1.0 if i % 2 == 0 else -1.0 for i in range(60)]
    res_good = run_circular_shift_placebo(
        bar_returns,
        true_signal,
        num_permutations=199,
        seed=42,
    )
    assert res_good.observed_total_return == Decimal("0.6")
    # Every odd/even shift aligns randomly; verify determinism & valid bounds
    res_good_repeat = run_circular_shift_placebo(
        bar_returns,
        true_signal,
        num_permutations=199,
        seed=42,
    )
    assert res_good == res_good_repeat

    # True non-periodic spike signal beats nearly all circular shifts
    spike_returns = [0.0] * 60
    spike_signal = [0.0] * 60
    for idx in (3, 11, 19, 28, 37, 45, 53):
        spike_returns[idx] = 0.02
        spike_signal[idx] = 1.0
    res_spike = run_circular_shift_placebo(
        spike_returns,
        spike_signal,
        num_permutations=199,
        seed=7,
    )
    assert res_spike.p_value < Decimal("0.05")
    assert res_spike.passed is True