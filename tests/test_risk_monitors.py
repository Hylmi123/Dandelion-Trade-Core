import math
from decimal import Decimal

import pytest

from src.intelligence import (
    DownsideBrakeConfig,
    DownsideConformalBrake,
    ORCAAlertLevel,
    ORCAConfig,
    ORCACorrelationMonitor,
    ResidualizedGarchBOCPD,
    ResidualizedGarchBOCPDConfig,
)


def test_orca_distinguishes_independent_vs_herding_assets() -> None:
    monitor = ORCACorrelationMonitor(ORCAConfig(min_assets=3, min_samples=20, lookback=40))

    # 3 orthogonal-ish waves -> low dominant eigenvalue ratio, high effective rank
    indep = {
        "BTC": [math.sin(i * 0.31) * 0.01 for i in range(40)],
        "ETH": [math.sin(i * 0.73 + 1.1) * 0.01 for i in range(40)],
        "SOL": [math.cos(i * 1.17 + 0.4) * 0.01 for i in range(40)],
    }
    snap_normal = monitor.evaluate(indep)
    assert snap_normal.alert_level == ORCAAlertLevel.NORMAL
    assert snap_normal.recommended_risk_multiplier == Decimal(1)
    assert snap_normal.effective_rank_ratio is not None and snap_normal.effective_rank_ratio > 0.8

    # 3 near-identical herding series -> dominant eigenvalue ~1.0, effective rank ~1.0
    base = [math.sin(i * 0.4) * 0.02 + math.cos(i * 0.15) * 0.01 for i in range(40)]
    herding = {
        "BTC": base,
        "ETH": [v * 1.1 for v in base],
        "SOL": [v * 1.3 for v in base],
    }
    snap_crit = monitor.evaluate(herding)
    assert snap_crit.alert_level == ORCAAlertLevel.CRITICAL
    assert snap_crit.recommended_risk_multiplier == Decimal("0.5")
    assert snap_crit.max_correlated_positions_cap == 1
    assert snap_crit.dominant_eigenvalue_ratio is not None
    assert snap_crit.dominant_eigenvalue_ratio > 0.99


def test_residualized_garch_bocpd_absorbs_calm_and_detects_persistent_shift() -> None:
    cfg = ResidualizedGarchBOCPDConfig(
        hazard_rate=0.05,
        short_run_horizon=3,
        break_prob_threshold=0.40,
        max_run_length=50,
    )
    detector = ResidualizedGarchBOCPD(cfg)

    # Calm zero-mean regime
    last_calm = detector.update(0.0)
    for i in range(30):
        last_calm = detector.update(0.002 if i % 2 == 0 else -0.002)
    assert last_calm.break_detected is False
    assert last_calm.recommended_risk_multiplier == Decimal(1)

    # Persistent severe mean/regime break raises short-run posterior dramatically
    break_states = [detector.update(0.06) for _ in range(4)]
    assert any(s.break_detected for s in break_states)
    assert any(s.recommended_risk_multiplier == Decimal("0.5") for s in break_states)

    with pytest.raises(ValueError, match="garch_alpha"):
        ResidualizedGarchBOCPDConfig(garch_alpha=0.5, garch_beta=0.5)


def test_downside_conformal_brake_only_throttles_downward() -> None:
    brake = DownsideConformalBrake(
        DownsideBrakeConfig(
            target_alpha=0.05,
            min_calibration_samples=20,
            breach_eval_window=20,
            excess_tolerance=0.02,
        )
    )
    # Calibration baseline in [-0.01, +0.02]
    for i in range(25):
        state = brake.update(-0.005 + (i % 5) * 0.004)
        assert state.recommended_risk_multiplier <= Decimal(1)

    # Sustained severe tail breaches trigger progressive downward brake (never > 1)
    throttled_states = [brake.update(-0.08 - (i * 0.002)) for i in range(15)]
    final = throttled_states[-1]
    assert final.rolling_breach_rate is not None and final.rolling_breach_rate > 0.5
    assert final.recommended_risk_multiplier == Decimal("0.25")