from decimal import Decimal

import pytest

from src.intelligence import (
    BrierCalibrationGuard,
    FillCostAwareMetaGate,
    HedgeConfig,
    HedgeOnlineEnsemble,
    RidgeLogitMetaLabeler,
)


def test_hedge_ensemble_updates_weights_inside_bounded_simplex() -> None:
    cfg = HedgeConfig(
        expert_names=("tsmom", "pullback", "range_mr"),
        learning_rate=0.2,
        min_weight=0.10,
        max_weight=0.65,
    )
    ens = HedgeOnlineEnsemble(cfg)
    assert ens.weights["tsmom"] == pytest.approx(1.0 / 3.0)

    # Repeatedly reward 'tsmom' (loss=0) and penalize others (loss=1)
    for _ in range(25):
        w = ens.update({"tsmom": 0.0, "pullback": 1.0, "range_mr": 1.0})

    assert sum(w.values()) == pytest.approx(1.0, abs=1e-6)
    assert w["tsmom"] == pytest.approx(0.65, abs=1e-6)
    assert w["pullback"] == pytest.approx(0.175, abs=1e-6)
    assert w["range_mr"] == pytest.approx(0.175, abs=1e-6)

    blended = ens.combine({"tsmom": 1.0, "pullback": 0.0, "range_mr": -1.0})
    assert blended == pytest.approx(0.65 - 0.175, abs=1e-6)

    with pytest.raises(ValueError, match="cannot exceed"):
        HedgeConfig(expert_names=("a", "b"), min_weight=0.6, max_weight=0.8)


def test_ridge_logit_meta_labeler_separates_linear_signal_with_sample_weights() -> None:
    features = [
        [-2.0, -1.0],
        [-1.5, -0.5],
        [-1.0, -1.2],
        [-0.8, -0.4],
        [0.8, 0.5],
        [1.1, 0.9],
        [1.6, 1.2],
        [2.2, 1.5],
    ]
    labels = [0, 0, 0, 0, 1, 1, 1, 1]
    weights = [1.0, 1.0, 0.8, 0.8, 0.8, 1.0, 1.0, 1.2]

    model = RidgeLogitMetaLabeler(l2_penalty=0.5)
    model.fit(features, labels, sample_weights=weights)

    p_low = model.predict_proba([-1.8, -1.0])
    p_high = model.predict_proba([1.8, 1.3])
    assert p_low < 0.25
    assert p_high > 0.75

    with pytest.raises(ValueError, match="Expected 2"):
        model.predict_proba([1.0])


def test_brier_guard_trips_fallback_and_meta_gate_enforces_ev() -> None:
    gate = FillCostAwareMetaGate(
        min_expected_value_usdt=Decimal(0),
        min_net_win_prob=Decimal("0.45"),
        fallback_risk_multiplier=Decimal("0.50"),
    )

    # Healthy high-EV trade
    ok = gate.evaluate(
        p_fill=0.80,
        p_net_win=0.65,
        avg_net_win_usdt=Decimal(150),
        avg_net_loss_usdt=Decimal(100),
    )
    assert ok.approved is True
    assert ok.used_fallback is False
    assert ok.expected_value_usdt > Decimal(0)

    # Negative-EV trade rejected
    bad = gate.evaluate(
        p_fill=0.80,
        p_net_win=0.35,
        avg_net_win_usdt=Decimal(100),
        avg_net_loss_usdt=Decimal(120),
    )
    assert bad.approved is False
    assert bad.recommended_risk_multiplier == Decimal(0)

    # Degraded Brier score (> 0.24) triggers automatic conservative fallback
    guard = BrierCalibrationGuard(window_size=10, min_samples=5, max_brier_score=0.24)
    for _ in range(5):
        guard.record(0.90, 0)  # terrible calibration -> Brier = 0.81
    assert guard.state().fallback_active is True

    fb = gate.evaluate(
        p_fill=0.90,
        p_net_win=0.90,
        avg_net_win_usdt=Decimal(150),
        avg_net_loss_usdt=Decimal(100),
        brier_guard=guard,
    )
    assert fb.used_fallback is True
    assert fb.recommended_risk_multiplier == Decimal("0.50")