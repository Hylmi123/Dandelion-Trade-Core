from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.models.schemas import OrderSide

_DECIMAL_ZERO = Decimal(0)
_DECIMAL_ONE = Decimal(1)
_MAX_FEE_RATE = Decimal("0.05")
_MIN_MAKER_FEE_RATE = Decimal("-0.01")
_BPS_MULTIPLIER = Decimal(10000)


class FeeRegistryError(Exception):
    """Base exception for venue fee registry errors."""


class UnknownVenueError(FeeRegistryError):
    """Raised when an exchange_id is not registered in the fee registry."""


class VenueIsolationError(FeeRegistryError):
    """Raised when a non-execution benchmark venue is requested for live execution."""


class FeeDataError(FeeRegistryError):
    """Raised when exchange fee metadata is malformed or non-finite."""


class ExecutionRole(str, Enum):
    """Liquidity role of an order leg."""

    MAKER = "MAKER"
    TAKER = "TAKER"


class FeeSyncSource(str, Enum):
    """Provenance of a venue or symbol fee schedule."""

    STATIC_DEFAULT = "static_default"
    LIVE_API = "live_api"
    MANUAL_OVERRIDE = "manual_override"


class TradingFeesClientProtocol(Protocol):
    """Minimal async interface for syncing live account fee tiers via CCXT."""

    async def fetch_trading_fees(self) -> Mapping[str, Mapping[str, object]]: ...


class TokenDiscount(BaseModel):
    """Exchange fee-token discount specification with explicit API eligibility guard."""

    model_config = ConfigDict(frozen=True)

    token_symbol: str = Field(..., min_length=1)
    discount_rate: Decimal = Field(..., ge=_DECIMAL_ZERO, lt=_DECIMAL_ONE)
    enabled: bool = Field(default=False)
    api_eligible: bool = Field(default=False)
    applies_to_maker: bool = Field(default=True)
    applies_to_taker: bool = Field(default=True)


def _ensure_utc(dt: datetime, label: str) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise FeeDataError(f"{label} must be a timezone-aware UTC datetime, got {dt!r}.")
    return dt.astimezone(UTC)


def _to_decimal(value: object, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise FeeDataError(f"Field '{field_name}' cannot be converted to Decimal: {value!r}.")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise FeeDataError(f"Field '{field_name}' is non-finite float: {value!r}.")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise FeeDataError(f"Field '{field_name}' is an empty string.")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise FeeDataError(f"Field '{field_name}' is not a valid decimal: {value!r}.") from exc
    else:
        raise FeeDataError(
            f"Unsupported type for Decimal field '{field_name}': {type(value).__name__}."
        )
    if not dec.is_finite():
        raise FeeDataError(f"Field '{field_name}' must be finite Decimal, got {dec!r}.")
    return dec


def _normalize_exchange_id(exchange_id: str) -> str:
    clean = exchange_id.strip().lower()
    if not clean:
        raise ValueError("exchange_id must not be empty.")
    return clean


def _normalize_symbol(symbol: str) -> str:
    clean = symbol.strip().upper()
    if not clean:
        raise ValueError("symbol must not be empty.")
    return clean


class VenueFeeProfile(BaseModel):
    """Perpetual futures fee, funding schedule, and execution eligibility for a venue."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str = Field(..., min_length=2)
    display_name: str = Field(..., min_length=2)
    tier_name: str = Field(default="VIP0", min_length=1)
    is_cex: bool = Field(default=True)
    execution_enabled: bool = Field(default=True)
    maker_fee_rate: Decimal = Field(..., ge=_MIN_MAKER_FEE_RATE, le=_MAX_FEE_RATE)
    taker_fee_rate: Decimal = Field(..., ge=_DECIMAL_ZERO, le=_MAX_FEE_RATE)
    token_discount: TokenDiscount | None = None
    funding_interval_hours: int = Field(default=8, ge=1, le=24)
    post_funding_caution_minutes: int = Field(default=120, ge=0, le=360)
    liquidation_fee_rate: Decimal = Field(default=Decimal("0.005"), ge=_DECIMAL_ZERO, le=_MAX_FEE_RATE)
    source: FeeSyncSource = Field(default=FeeSyncSource.STATIC_DEFAULT)
    updated_at: datetime | None = None
    notes: str = Field(default="")

    @model_validator(mode="after")
    def _validate_profile(self) -> VenueFeeProfile:
        if 24 % self.funding_interval_hours != 0:
            raise ValueError(
                f"funding_interval_hours ({self.funding_interval_hours}) must evenly divide 24."
            )
        if not self.maker_fee_rate.is_finite() or not self.taker_fee_rate.is_finite():
            raise ValueError("Fee rates must be finite Decimals.")
        if not self.liquidation_fee_rate.is_finite():
            raise ValueError("liquidation_fee_rate must be a finite Decimal.")
        if self.updated_at is not None:
            _ensure_utc(self.updated_at, "updated_at")
        if self.execution_enabled and not self.is_cex:
            raise ValueError(
                f"Non-CEX venue '{self.exchange_id}' cannot have execution_enabled=True "
                "under strict CEX market isolation."
            )
        return self

    def effective_fee_rate(
        self,
        role: ExecutionRole,
        *,
        is_api_order: bool = True,
    ) -> Decimal:
        """Return effective single-leg fee rate after eligible token discount."""
        base_rate = self.maker_fee_rate if role == ExecutionRole.MAKER else self.taker_fee_rate
        if base_rate <= _DECIMAL_ZERO or self.token_discount is None:
            return base_rate

        discount = self.token_discount
        if not discount.enabled:
            return base_rate
        if is_api_order and not discount.api_eligible:
            return base_rate
        if role == ExecutionRole.MAKER and not discount.applies_to_maker:
            return base_rate
        if role == ExecutionRole.TAKER and not discount.applies_to_taker:
            return base_rate

        return base_rate * (_DECIMAL_ONE - discount.discount_rate)

    def effective_round_trip_fee_rate(
        self,
        *,
        entry_role: ExecutionRole,
        exit_role: ExecutionRole,
        is_api_order: bool = True,
    ) -> Decimal:
        """Return combined entry + exit fee rate as a fraction of notional."""
        return self.effective_fee_rate(entry_role, is_api_order=is_api_order) + (
            self.effective_fee_rate(exit_role, is_api_order=is_api_order)
        )

    def previous_funding_time_utc(self, now_utc: datetime) -> datetime:
        """Return the most recent UTC funding settlement timestamp <= now_utc."""
        utc_now = _ensure_utc(now_utc, "now_utc")
        interval = self.funding_interval_hours
        prev_hour = (utc_now.hour // interval) * interval
        return utc_now.replace(hour=prev_hour, minute=0, second=0, microsecond=0)

    def next_funding_time_utc(self, now_utc: datetime) -> datetime:
        """Return the next UTC funding settlement timestamp strictly > now_utc."""
        return self.previous_funding_time_utc(now_utc) + timedelta(
            hours=self.funding_interval_hours
        )

    def is_in_post_funding_caution_window(self, now_utc: datetime) -> bool:
        """Return True if now_utc falls within post_funding_caution_minutes after settlement."""
        if self.post_funding_caution_minutes == 0:
            return False
        utc_now = _ensure_utc(now_utc, "now_utc")
        prev_settlement = self.previous_funding_time_utc(utc_now)
        elapsed = utc_now - prev_settlement
        return timedelta(0) <= elapsed < timedelta(minutes=self.post_funding_caution_minutes)

    def estimate_funding_cost_rate(
        self,
        funding_rate_per_interval: Decimal,
        *,
        holding_hours: Decimal,
        side: OrderSide,
    ) -> Decimal:
        """Estimate signed funding cost as fraction of notional (+ means cost, - means rebate)."""
        if not funding_rate_per_interval.is_finite():
            raise ValueError("funding_rate_per_interval must be finite Decimal.")
        if not holding_hours.is_finite() or holding_hours < _DECIMAL_ZERO:
            raise ValueError(f"holding_hours must be finite and >= 0, got {holding_hours!r}.")
        if holding_hours == _DECIMAL_ZERO or funding_rate_per_interval == _DECIMAL_ZERO:
            return _DECIMAL_ZERO

        intervals = holding_hours / Decimal(self.funding_interval_hours)
        direction_sign = _DECIMAL_ONE if side == OrderSide.LONG else Decimal(-1)
        return funding_rate_per_interval * intervals * direction_sign


class CostGateResult(BaseModel):
    """Deterministic fee- and funding-adjusted feasibility assessment for a candidate trade."""

    model_config = ConfigDict(frozen=True)

    approved: bool
    exchange_id: str
    entry_role: ExecutionRole
    exit_role: ExecutionRole
    expected_move_pct: Decimal
    round_trip_fee_pct: Decimal
    spread_pct: Decimal
    estimated_slippage_pct: Decimal
    signed_funding_cost_pct: Decimal
    conservative_funding_drag_pct: Decimal
    total_effective_cost_pct: Decimal
    net_expected_move_pct: Decimal
    move_to_cost_ratio: Decimal | None
    min_move_to_cost_ratio: Decimal
    in_post_funding_caution_window: bool
    rejection_reason: str | None = None


class VenueFeeComparison(BaseModel):
    """Ranked comparison entry across venues for routing or benchmarking."""

    model_config = ConfigDict(frozen=True)

    exchange_id: str
    display_name: str
    tier_name: str
    is_cex: bool
    execution_enabled: bool
    entry_fee_rate: Decimal
    exit_fee_rate: Decimal
    round_trip_fee_rate: Decimal
    round_trip_fee_bps: Decimal
    funding_interval_hours: int
    source: FeeSyncSource


def evaluate_cost_gate(
    profile: VenueFeeProfile,
    *,
    expected_move_pct: Decimal,
    entry_role: ExecutionRole,
    exit_role: ExecutionRole,
    spread_pct: Decimal = _DECIMAL_ZERO,
    estimated_slippage_pct: Decimal = _DECIMAL_ZERO,
    holding_hours: Decimal = _DECIMAL_ZERO,
    funding_rate_per_interval: Decimal = _DECIMAL_ZERO,
    side: OrderSide = OrderSide.LONG,
    min_move_to_cost_ratio: Decimal = Decimal("4.0"),
    is_api_order: bool = True,
    now_utc: datetime | None = None,
) -> CostGateResult:
    """Evaluate whether expected price move clears total platform costs with safety margin."""
    if not expected_move_pct.is_finite() or expected_move_pct <= _DECIMAL_ZERO:
        raise ValueError(f"expected_move_pct must be finite and > 0, got {expected_move_pct!r}.")
    if not spread_pct.is_finite() or spread_pct < _DECIMAL_ZERO:
        raise ValueError(f"spread_pct must be finite and >= 0, got {spread_pct!r}.")
    if not estimated_slippage_pct.is_finite() or estimated_slippage_pct < _DECIMAL_ZERO:
        raise ValueError(
            f"estimated_slippage_pct must be finite and >= 0, got {estimated_slippage_pct!r}."
        )
    if not min_move_to_cost_ratio.is_finite() or min_move_to_cost_ratio <= _DECIMAL_ZERO:
        raise ValueError(
            f"min_move_to_cost_ratio must be finite and > 0, got {min_move_to_cost_ratio!r}."
        )

    round_trip_fee_pct = profile.effective_round_trip_fee_rate(
        entry_role=entry_role,
        exit_role=exit_role,
        is_api_order=is_api_order,
    )
    signed_funding_cost_pct = profile.estimate_funding_cost_rate(
        funding_rate_per_interval,
        holding_hours=holding_hours,
        side=side,
    )
    conservative_funding_drag_pct = max(_DECIMAL_ZERO, signed_funding_cost_pct)
    total_effective_cost_pct = (
        round_trip_fee_pct + spread_pct + estimated_slippage_pct + conservative_funding_drag_pct
    )
    net_expected_move_pct = expected_move_pct - (
        round_trip_fee_pct + spread_pct + estimated_slippage_pct + signed_funding_cost_pct
    )

    in_caution = (
        False
        if now_utc is None
        else profile.is_in_post_funding_caution_window(now_utc)
    )

    move_to_cost_ratio: Decimal | None
    approved = True
    rejection_reason: str | None = None

    if total_effective_cost_pct > _DECIMAL_ZERO:
        move_to_cost_ratio = expected_move_pct / total_effective_cost_pct
        if move_to_cost_ratio < min_move_to_cost_ratio:
            approved = False
            rejection_reason = (
                f"Expected move ({expected_move_pct:.6f}) to cost ({total_effective_cost_pct:.6f}) "
                f"ratio {move_to_cost_ratio:.2f} < minimum required {min_move_to_cost_ratio:.2f} "
                f"on '{profile.exchange_id}' ({entry_role.value}->{exit_role.value})."
            )
    else:
        move_to_cost_ratio = None

    if approved and net_expected_move_pct <= _DECIMAL_ZERO:
        approved = False
        rejection_reason = (
            f"Net expected move after costs ({net_expected_move_pct:.6f}) is non-positive "
            f"on '{profile.exchange_id}'."
        )

    return CostGateResult(
        approved=approved,
        exchange_id=profile.exchange_id,
        entry_role=entry_role,
        exit_role=exit_role,
        expected_move_pct=expected_move_pct,
        round_trip_fee_pct=round_trip_fee_pct,
        spread_pct=spread_pct,
        estimated_slippage_pct=estimated_slippage_pct,
        signed_funding_cost_pct=signed_funding_cost_pct,
        conservative_funding_drag_pct=conservative_funding_drag_pct,
        total_effective_cost_pct=total_effective_cost_pct,
        net_expected_move_pct=net_expected_move_pct,
        move_to_cost_ratio=move_to_cost_ratio,
        min_move_to_cost_ratio=min_move_to_cost_ratio,
        in_post_funding_caution_window=in_caution,
        rejection_reason=rejection_reason,
    )


class VenueFeeRegistry:
    """Centralized registry of perpetual futures venue fees and symbol-level overrides."""

    def __init__(self, profiles: Sequence[VenueFeeProfile] = ()) -> None:
        self._profiles: dict[str, VenueFeeProfile] = {}
        self._symbol_overrides: dict[tuple[str, str], VenueFeeProfile] = {}
        for profile in profiles:
            self.register_profile(profile)

    def register_profile(self, profile: VenueFeeProfile) -> None:
        key = _normalize_exchange_id(profile.exchange_id)
        if key != profile.exchange_id:
            profile = profile.model_copy(update={"exchange_id": key})
        self._profiles[key] = profile

    def list_exchange_ids(self, *, only_execution_enabled: bool = False) -> tuple[str, ...]:
        ids = [
            exchange_id
            for exchange_id, profile in self._profiles.items()
            if not only_execution_enabled or profile.execution_enabled
        ]
        return tuple(sorted(ids))

    def get_profile(
        self,
        exchange_id: str,
        *,
        symbol: str | None = None,
        require_execution_enabled: bool = True,
    ) -> VenueFeeProfile:
        key = _normalize_exchange_id(exchange_id)
        if key not in self._profiles:
            raise UnknownVenueError(f"Exchange '{exchange_id}' is not registered in VenueFeeRegistry.")

        if symbol is not None:
            sym_key = (key, _normalize_symbol(symbol))
            profile = self._symbol_overrides.get(sym_key, self._profiles[key])
        else:
            profile = self._profiles[key]

        if require_execution_enabled and not profile.execution_enabled:
            raise VenueIsolationError(
                f"Venue '{profile.exchange_id}' is benchmark-only (execution_enabled=False) "
                "and cannot be used for live CEX execution."
            )
        return profile

    def set_symbol_override(
        self,
        exchange_id: str,
        symbol: str,
        *,
        maker_fee_rate: Decimal,
        taker_fee_rate: Decimal,
        source: FeeSyncSource = FeeSyncSource.MANUAL_OVERRIDE,
        updated_at: datetime | None = None,
        notes: str = "",
    ) -> VenueFeeProfile:
        base = self.get_profile(exchange_id, require_execution_enabled=False)
        utc_ts = None if updated_at is None else _ensure_utc(updated_at, "updated_at")
        override = base.model_copy(
            update={
                "maker_fee_rate": maker_fee_rate,
                "taker_fee_rate": taker_fee_rate,
                "source": source,
                "updated_at": utc_ts,
                "notes": notes or f"Symbol override for {_normalize_symbol(symbol)}",
            }
        )
        # Re-validate constraints explicitly because model_copy bypasses validators.
        validated = VenueFeeProfile.model_validate(override.model_dump())
        self._symbol_overrides[(validated.exchange_id, _normalize_symbol(symbol))] = validated
        return validated

    def sync_from_ccxt_fees(
        self,
        exchange_id: str,
        raw_fees: Mapping[str, Mapping[str, object]],
        *,
        updated_at: datetime | None = None,
    ) -> int:
        """Ingest a CCXT fetch_trading_fees() mapping into symbol-level fee overrides."""
        base = self.get_profile(exchange_id, require_execution_enabled=False)
        if not isinstance(raw_fees, Mapping):
            raise FeeDataError("raw_fees must be a mapping of symbol -> fee dict.")

        utc_ts = None if updated_at is None else _ensure_utc(updated_at, "updated_at")
        updated_count = 0

        for symbol, fee_entry in raw_fees.items():
            if not isinstance(symbol, str) or not isinstance(fee_entry, Mapping):
                raise FeeDataError(f"Malformed trading fee entry for symbol key {symbol!r}.")
            maker_raw = fee_entry.get("maker")
            taker_raw = fee_entry.get("taker")
            if maker_raw is None or taker_raw is None:
                continue

            maker_rate = _to_decimal(maker_raw, f"{symbol}.maker")
            taker_rate = _to_decimal(taker_raw, f"{symbol}.taker")
            self.set_symbol_override(
                base.exchange_id,
                symbol,
                maker_fee_rate=maker_rate,
                taker_fee_rate=taker_rate,
                source=FeeSyncSource.LIVE_API,
                updated_at=utc_ts,
                notes=f"Synced from live API for {_normalize_symbol(symbol)}",
            )
            updated_count += 1

        return updated_count

    async def sync_live_trading_fees(
        self,
        exchange_id: str,
        client: TradingFeesClientProtocol,
        *,
        now_utc: datetime | None = None,
    ) -> int:
        """Fetch live account fee tiers from a CCXT-compatible async client and store overrides."""
        raw_fees = await client.fetch_trading_fees()
        return self.sync_from_ccxt_fees(
            exchange_id,
            raw_fees,
            updated_at=now_utc,
        )

    def compare_execution_venues(
        self,
        exchange_ids: Sequence[str] | None = None,
        *,
        symbol: str | None = None,
        entry_role: ExecutionRole = ExecutionRole.MAKER,
        exit_role: ExecutionRole = ExecutionRole.MAKER,
        only_execution_enabled: bool = True,
        is_api_order: bool = True,
    ) -> tuple[VenueFeeComparison, ...]:
        """Rank registered venues from lowest to highest effective round-trip fee."""
        targets = (
            list(exchange_ids)
            if exchange_ids is not None
            else list(self.list_exchange_ids(only_execution_enabled=only_execution_enabled))
        )
        comparisons: list[VenueFeeComparison] = []
        for exchange_id in targets:
            profile = self.get_profile(
                exchange_id,
                symbol=symbol,
                require_execution_enabled=only_execution_enabled,
            )
            entry_fee = profile.effective_fee_rate(entry_role, is_api_order=is_api_order)
            exit_fee = profile.effective_fee_rate(exit_role, is_api_order=is_api_order)
            rt_fee = entry_fee + exit_fee
            comparisons.append(
                VenueFeeComparison(
                    exchange_id=profile.exchange_id,
                    display_name=profile.display_name,
                    tier_name=profile.tier_name,
                    is_cex=profile.is_cex,
                    execution_enabled=profile.execution_enabled,
                    entry_fee_rate=entry_fee,
                    exit_fee_rate=exit_fee,
                    round_trip_fee_rate=rt_fee,
                    round_trip_fee_bps=rt_fee * _BPS_MULTIPLIER,
                    funding_interval_hours=profile.funding_interval_hours,
                    source=profile.source,
                )
            )

        comparisons.sort(key=lambda item: (item.round_trip_fee_rate, item.exchange_id))
        return tuple(comparisons)


def build_default_fee_registry() -> VenueFeeRegistry:
    """Create default VIP0/base-tier perpetual futures fee registry (late-2026 baseline)."""
    return VenueFeeRegistry(
        profiles=(
            VenueFeeProfile(
                exchange_id="binanceusdm",
                display_name="Binance USDS-M Futures",
                tier_name="VIP0",
                is_cex=True,
                execution_enabled=True,
                maker_fee_rate=Decimal("0.00020"),
                taker_fee_rate=Decimal("0.00050"),
                token_discount=TokenDiscount(
                    token_symbol="BNB",
                    discount_rate=Decimal("0.10"),
                    enabled=False,
                    api_eligible=True,
                ),
                funding_interval_hours=8,
                notes="Base tier; 10% BNB discount applies when enabled and funded.",
            ),
            VenueFeeProfile(
                exchange_id="okx",
                display_name="OKX Perpetual Swap",
                tier_name="Regular",
                is_cex=True,
                execution_enabled=True,
                maker_fee_rate=Decimal("0.00020"),
                taker_fee_rate=Decimal("0.00050"),
                funding_interval_hours=8,
                notes="Standard USDT/USDC perpetual tier; some pairs settle more frequently.",
            ),
            VenueFeeProfile(
                exchange_id="gate",
                display_name="Gate.io USDT Perpetual",
                tier_name="VIP0",
                is_cex=True,
                execution_enabled=True,
                maker_fee_rate=Decimal("0.00020"),
                taker_fee_rate=Decimal("0.00050"),
                funding_interval_hours=8,
                notes="Broad altcoin coverage; enforce strict liquidity & spread filtering.",
            ),
            VenueFeeProfile(
                exchange_id="bybit",
                display_name="Bybit USDT Perpetual",
                tier_name="Non-VIP",
                is_cex=True,
                execution_enabled=True,
                maker_fee_rate=Decimal("0.00020"),
                taker_fee_rate=Decimal("0.00055"),
                token_discount=TokenDiscount(
                    token_symbol="MNT",
                    discount_rate=Decimal("0.10"),
                    enabled=False,
                    api_eligible=False,
                ),
                funding_interval_hours=8,
                notes="MNT fee discount is NOT eligible for API bot orders.",
            ),
            VenueFeeProfile(
                exchange_id="bitget",
                display_name="Bitget USDT-M Futures",
                tier_name="VIP0",
                is_cex=True,
                execution_enabled=True,
                maker_fee_rate=Decimal("0.00020"),
                taker_fee_rate=Decimal("0.00060"),
                funding_interval_hours=8,
                notes="Base tier taker fee is 6 bps.",
            ),
            VenueFeeProfile(
                exchange_id="kucoinfutures",
                display_name="KuCoin Futures",
                tier_name="LV0",
                is_cex=True,
                execution_enabled=True,
                maker_fee_rate=Decimal("0.00020"),
                taker_fee_rate=Decimal("0.00060"),
                funding_interval_hours=8,
                notes="Base tier taker fee is 6 bps; verify L2 depth per contract.",
            ),
            VenueFeeProfile(
                exchange_id="hyperliquid",
                display_name="Hyperliquid Perps (Benchmark)",
                tier_name="Tier0",
                is_cex=False,
                execution_enabled=False,
                maker_fee_rate=Decimal("0.00015"),
                taker_fee_rate=Decimal("0.00045"),
                funding_interval_hours=1,
                post_funding_caution_minutes=10,
                notes="On-chain CLOB benchmark only; blocked for live CEX execution.",
            ),
        )
    )