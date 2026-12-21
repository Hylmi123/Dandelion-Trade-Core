from __future__ import annotations

import math
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.models.schemas import (
    IndicatorPayload,
    MarketType,
    RuleEvaluationDetail,
    RuleOperator,
    ScoringRule,
    SignalAction,
    SignalDecision,
    StrategyRegime,
)

_WEIGHT_TOLERANCE: float = 1e-6


class StrategyProfile(BaseModel):
    model_config = ConfigDict(frozen=True)

    profile_id: str
    name: str
    regime: StrategyRegime
    direction: Literal["LONG", "SHORT"]
    activation_threshold: float = Field(default=75.0)
    rules: tuple[ScoringRule, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_profile_consistency(self) -> StrategyProfile:
        if not math.isfinite(self.activation_threshold) or not (
            0.0 < self.activation_threshold <= 100.0
        ):
            raise ValueError(
                "activation_threshold must be finite and within (0.0, 100.0], "
                f"got {self.activation_threshold!r}."
            )

        total_weight = 0.0
        for rule in self.rules:
            if not math.isfinite(rule.weight) or rule.weight < 0.0:
                raise ValueError(
                    f"Rule '{rule.rule_id}' weight must be finite and >= 0.0, got {rule.weight!r}."
                )

            if not math.isfinite(rule.threshold_min):
                raise ValueError(
                    f"Rule '{rule.rule_id}' threshold_min must be finite, "
                    f"got {rule.threshold_min!r}."
                )

            if rule.operator == RuleOperator.BETWEEN:
                if rule.threshold_max is None or not math.isfinite(rule.threshold_max):
                    raise ValueError(
                        f"Rule '{rule.rule_id}' with operator 'between' requires a finite "
                        "threshold_max."
                    )
                if rule.threshold_max <= rule.threshold_min:
                    raise ValueError(
                        f"Rule '{rule.rule_id}' threshold_max ({rule.threshold_max}) must be "
                        f"strictly greater than threshold_min ({rule.threshold_min})."
                    )

            if rule.regime != self.regime:
                raise ValueError(
                    f"Rule '{rule.rule_id}' regime '{rule.regime.value}' does not match "
                    f"profile regime '{self.regime.value}'."
                )

            if rule.direction != self.direction:
                raise ValueError(
                    f"Rule '{rule.rule_id}' direction '{rule.direction}' does not match "
                    f"profile direction '{self.direction}'."
                )

            self._validate_contradictory_rule(rule)
            total_weight += rule.weight

        if total_weight > 100.0 + _WEIGHT_TOLERANCE:
            raise ValueError(
                f"Total rule weight ({total_weight}) exceeds maximum allowed 100.0 "
                f"for profile '{self.profile_id}'."
            )

        return self

    def _validate_contradictory_rule(self, rule: ScoringRule) -> None:
        if rule.metric != "rsi_14":
            return

        if self.regime == StrategyRegime.MOMENTUM_BREAKOUT:
            if (
                self.direction == "LONG"
                and rule.operator in (RuleOperator.LT, RuleOperator.LTE)
                and rule.threshold_min <= 35.0
            ):
                raise ValueError(
                    f"Contradictory rule '{rule.rule_id}': MOMENTUM_BREAKOUT LONG cannot use "
                    f"oversold RSI filter ({rule.operator.value} {rule.threshold_min} <= 35.0)."
                )
            if (
                self.direction == "SHORT"
                and rule.operator in (RuleOperator.GT, RuleOperator.GTE)
                and rule.threshold_min >= 65.0
            ):
                raise ValueError(
                    f"Contradictory rule '{rule.rule_id}': MOMENTUM_BREAKOUT SHORT cannot use "
                    f"overbought RSI filter ({rule.operator.value} {rule.threshold_min} >= 65.0)."
                )

        if self.regime == StrategyRegime.MEAN_REVERSION:
            if (
                self.direction == "LONG"
                and rule.operator in (RuleOperator.GT, RuleOperator.GTE)
                and rule.threshold_min > 65.0
            ):
                raise ValueError(
                    f"Contradictory rule '{rule.rule_id}': MEAN_REVERSION LONG cannot chase "
                    f"overbought RSI filter ({rule.operator.value} {rule.threshold_min} > 65.0)."
                )
            if (
                self.direction == "SHORT"
                and rule.operator in (RuleOperator.LT, RuleOperator.LTE)
                and rule.threshold_min < 35.0
            ):
                raise ValueError(
                    f"Contradictory rule '{rule.rule_id}': MEAN_REVERSION SHORT cannot chase "
                    f"oversold RSI filter ({rule.operator.value} {rule.threshold_min} < 35.0)."
                )


class WeightedScoringEngine:
    def __init__(self, profile: StrategyProfile) -> None:
        self.profile: StrategyProfile = profile

    @staticmethod
    def _extract_metric(payload: IndicatorPayload, metric: str) -> tuple[float | None, str | None]:
        if metric == "price_vs_ema200_pct":
            if payload.ema_200 is None:
                return None, "Metric 'price_vs_ema200_pct' is unavailable (None)"
            if not math.isfinite(payload.ema_200) or payload.ema_200 == 0.0:
                return None, "Metric 'price_vs_ema200_pct' has invalid ema_200 value"
            val = ((payload.close_price - payload.ema_200) / payload.ema_200) * 100.0
            return (
                (val, None)
                if math.isfinite(val)
                else (None, "Metric 'price_vs_ema200_pct' is non-finite")
            )

        if metric == "price_vs_ema50_pct":
            if payload.ema_50 is None:
                return None, "Metric 'price_vs_ema50_pct' is unavailable (None)"
            if not math.isfinite(payload.ema_50) or payload.ema_50 == 0.0:
                return None, "Metric 'price_vs_ema50_pct' has invalid ema_50 value"
            val = ((payload.close_price - payload.ema_50) / payload.ema_50) * 100.0
            return (
                (val, None)
                if math.isfinite(val)
                else (None, "Metric 'price_vs_ema50_pct' is non-finite")
            )

        if metric == "rsi_14":
            if payload.rsi_14 is None or not math.isfinite(payload.rsi_14):
                return None, "Metric 'rsi_14' is unavailable (None)"
            return float(payload.rsi_14), None

        if metric == "adx_14":
            if payload.adx_14 is None or not math.isfinite(payload.adx_14):
                return None, "Metric 'adx_14' is unavailable (None)"
            return float(payload.adx_14), None

        if metric == "orderbook_imbalance":
            if payload.orderbook_imbalance is None or not math.isfinite(
                payload.orderbook_imbalance
            ):
                return None, "Metric 'orderbook_imbalance' is unavailable (None)"
            return float(payload.orderbook_imbalance), None

        return None, f"Unsupported metric '{metric}'"

    @staticmethod
    def _evaluate_operator(observed: float, rule: ScoringRule) -> bool:
        op = rule.operator
        low = rule.threshold_min
        if op == RuleOperator.GT:
            return observed > low
        if op == RuleOperator.GTE:
            return observed >= low
        if op == RuleOperator.LT:
            return observed < low
        if op == RuleOperator.LTE:
            return observed <= low
        if op == RuleOperator.BETWEEN:
            assert rule.threshold_max is not None
            return low <= observed <= rule.threshold_max
        raise ValueError(f"Unsupported operator: {op!r}")

    def evaluate(self, payload: IndicatorPayload) -> SignalDecision:
        if not math.isfinite(payload.close_price) or payload.close_price <= 0.0:
            raise ValueError(
                f"IndicatorPayload close_price must be positive and finite, "
                f"got {payload.close_price!r}."
            )

        details: list[RuleEvaluationDetail] = []
        raw_total_score = 0.0

        for rule in self.profile.rules:
            observed, unavailable_reason = self._extract_metric(payload, rule.metric)
            max_pts = float(rule.weight)

            if observed is None:
                details.append(
                    RuleEvaluationDetail(
                        rule_id=rule.rule_id,
                        passed=False,
                        observed_value=None,
                        points_awarded=0.0,
                        max_points=max_pts,
                        reason=unavailable_reason or f"Metric '{rule.metric}' is unavailable (None)",
                    )
                )
                continue

            passed = self._evaluate_operator(observed, rule)
            points_awarded = max_pts if passed else 0.0
            raw_total_score += points_awarded

            if passed:
                reason = (
                    f"Passed: {rule.metric}={observed:.6f} satisfies "
                    f"{rule.operator.value} {rule.threshold_min}"
                )
            else:
                reason = (
                    f"Failed: {rule.metric}={observed:.6f} did not satisfy "
                    f"{rule.operator.value} {rule.threshold_min}"
                )

            details.append(
                RuleEvaluationDetail(
                    rule_id=rule.rule_id,
                    passed=passed,
                    observed_value=observed,
                    points_awarded=points_awarded,
                    max_points=max_pts,
                    reason=reason,
                )
            )

        # Guard against floating-point overshoot (e.g., 100.0000004 > 100.0 schema bound).
        total_score = min(100.0, max(0.0, raw_total_score))
        threshold = float(self.profile.activation_threshold)
        if total_score >= threshold:
            action = SignalAction.BUY if self.profile.direction == "LONG" else SignalAction.SELL
            rejection_reason: str | None = None
        else:
            action = SignalAction.HOLD
            deficit = threshold - total_score
            rejection_reason = (
                f"Score {total_score:.4f} is below activation_threshold {threshold:.4f} "
                f"(deficit: {deficit:.4f})."
            )

        return SignalDecision(
            decision_id=uuid4(),
            market_type=MarketType.CEX_PERPETUAL_FUTURES,
            symbol=payload.symbol,
            timestamp=payload.timestamp,
            regime=self.profile.regime,
            action=action,
            total_score=total_score,
            activation_threshold=threshold,
            breakdown=tuple(details),
            rejection_reason=rejection_reason,
        )


def build_default_trend_pullback_profile() -> StrategyProfile:
    return StrategyProfile(
        profile_id="default_trend_pullback_long_v2",
        name="Default Trend Pullback Long",
        regime=StrategyRegime.TREND_PULLBACK,
        direction="LONG",
        activation_threshold=75.0,
        rules=(
            ScoringRule(
                rule_id="tp_long_macro_ema200",
                description="Close price above EMA200 indicates bullish macro trend",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="LONG",
                metric="price_vs_ema200_pct",
                operator=RuleOperator.GT,
                threshold_min=0.0,
                threshold_max=None,
                weight=30.0,
            ),
            ScoringRule(
                rule_id="tp_long_adx_strength",
                description="ADX(14) >= 25 confirms trend strength",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="LONG",
                metric="adx_14",
                operator=RuleOperator.GTE,
                threshold_min=25.0,
                threshold_max=None,
                weight=20.0,
            ),
            ScoringRule(
                rule_id="tp_long_rsi_pullback",
                description="RSI(14) between 40 and 48 captures healthy pullback",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="LONG",
                metric="rsi_14",
                operator=RuleOperator.BETWEEN,
                threshold_min=40.0,
                threshold_max=48.0,
                weight=25.0,
            ),
            ScoringRule(
                rule_id="tp_long_orderbook_imbalance",
                description="Orderbook imbalance >= 1.3 shows net bid pressure",
                regime=StrategyRegime.TREND_PULLBACK,
                direction="LONG",
                metric="orderbook_imbalance",
                operator=RuleOperator.GTE,
                threshold_min=1.3,
                threshold_max=None,
                weight=25.0,
            ),
        ),
    )