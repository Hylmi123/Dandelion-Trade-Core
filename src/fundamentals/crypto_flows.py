from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.regime.mtf_regime import compute_funding_persistence, compute_zscore


def _ensure_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be a timezone-aware UTC datetime, got {value!r}.")
    return value.astimezone(UTC)


class TimestampedMetricPoint(BaseModel):
    """Point-in-time external fundamental observation keyed by actual publication time."""

    model_config = ConfigDict(frozen=True)

    observation_at_utc: datetime
    available_at_utc: datetime
    value: Decimal

    @field_validator("observation_at_utc", "available_at_utc")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, "metric_timestamp")


class CryptoFlowConfig(BaseModel):
    """Thresholds and TTL staleness limits for crypto-native capital-flow analysis."""

    model_config = ConfigDict(frozen=True)

    min_oi_mcap_samples: int = Field(default=12, ge=3)
    oi_crowding_z_threshold: float = Field(default=2.0, gt=0.0)
    persistent_funding_threshold: float = Field(default=0.0003, gt=0.0)
    persistent_funding_min_bars: int = Field(default=6, ge=1)
    high_basis_pct_threshold: Decimal = Field(default=Decimal("0.003"), gt=Decimal(0))
    min_spot_to_perp_ratio: Decimal = Field(default=Decimal("0.20"), gt=Decimal(0))
    btc_dom_drain_roc_pct: Decimal = Field(default=Decimal("0.015"), gt=Decimal(0))
    min_alt_breadth_above_ema20: Decimal = Field(default=Decimal("0.35"), ge=Decimal(0), le=Decimal(1))
    etf_flow_ttl_seconds: int = Field(default=172_800, gt=0)
    stablecoin_ttl_seconds: int = Field(default=172_800, gt=0)
    stale_feed_risk_multiplier: Decimal = Field(
        default=Decimal("0.85"),
        gt=Decimal(0),
        le=Decimal(1),
    )


class CryptoFlowSnapshot(BaseModel):
    """Deterministic capital-flow and leverage-crowding snapshot for Layer 1/2."""

    model_config = ConfigDict(frozen=True)

    as_of_utc: datetime
    oi_to_mcap_ratio: Decimal | None = None
    oi_to_mcap_zscore: float | None = None
    funding_persistence_count: int = Field(default=0, ge=0)
    spot_perp_basis_pct: Decimal | None = None
    spot_to_perp_volume_ratio: Decimal | None = None
    coinbase_premium_pct: Decimal | None = None
    etf_cumulative_5d_usdt: Decimal | None = None
    stablecoin_growth_pct: Decimal | None = None
    btc_dominance_roc_pct: Decimal | None = None
    alts_above_ema20_pct: Decimal | None = None
    leverage_crowded: bool
    institutional_headwind: bool
    altcoin_drain_active: bool
    allow_altcoin_longs: bool
    recommend_tighter_exits: bool
    flow_risk_multiplier: Decimal = Field(..., gt=Decimal(0), le=Decimal(1))
    stale_feeds: tuple[str, ...] = ()
    reason: str


def select_point_in_time_series(
    points: Sequence[TimestampedMetricPoint],
    *,
    as_of_utc: datetime,
    ttl_seconds: int,
) -> tuple[tuple[TimestampedMetricPoint, ...], bool]:
    """Return sorted observations with available_at_utc <= as_of_utc plus staleness flag."""
    utc_now = _ensure_utc(as_of_utc, "as_of_utc")
    visible = [pt for pt in points if pt.available_at_utc <= utc_now]
    if not visible:
        return (), True
    visible.sort(key=lambda pt: (pt.available_at_utc, pt.observation_at_utc))
    age_seconds = (utc_now - visible[-1].available_at_utc).total_seconds()
    return tuple(visible), age_seconds > float(ttl_seconds)


def compute_oi_to_mcap_ratio(
    open_interest_usdt: Decimal | None,
    market_cap_usdt: Decimal | None,
) -> Decimal | None:
    """Compute leverage intensity ratio OI / Market Cap."""
    if open_interest_usdt is None or market_cap_usdt is None or market_cap_usdt <= Decimal(0):
        return None
    if open_interest_usdt < Decimal(0):
        return None
    return open_interest_usdt / market_cap_usdt


def compute_spot_perp_basis_pct(
    perp_price: Decimal | None,
    spot_price: Decimal | None,
) -> Decimal | None:
    """Compute spot-to-perpetual basis fraction: (perp - spot) / spot."""
    if perp_price is None or spot_price is None or spot_price <= Decimal(0):
        return None
    return (perp_price - spot_price) / spot_price


def compute_spot_to_perp_volume_ratio(
    spot_volume_usdt: Decimal | None,
    perp_volume_usdt: Decimal | None,
) -> Decimal | None:
    """Compute ratio of spot volume to perpetual volume to gauge leverage vs spot demand."""
    if spot_volume_usdt is None or perp_volume_usdt is None or perp_volume_usdt <= Decimal(0):
        return None
    if spot_volume_usdt < Decimal(0):
        return None
    return spot_volume_usdt / perp_volume_usdt


def compute_coinbase_premium_pct(
    coinbase_usd_price: Decimal | None,
    offshore_usdt_price: Decimal | None,
) -> Decimal | None:
    """Compute US institutional demand proxy: (Coinbase USD - Offshore USDT) / Offshore USDT."""
    if coinbase_usd_price is None or offshore_usdt_price is None:
        return None
    if offshore_usdt_price <= Decimal(0) or coinbase_usd_price <= Decimal(0):
        return None
    return (coinbase_usd_price - offshore_usdt_price) / offshore_usdt_price


class CryptoFlowAnalyzer:
    """Combines real-time derivatives flows with point-in-time institutional & breadth metrics."""

    def __init__(self, config: CryptoFlowConfig | None = None) -> None:
        self._config: CryptoFlowConfig = config or CryptoFlowConfig()

    @property
    def config(self) -> CryptoFlowConfig:
        return self._config

    def evaluate(
        self,
        *,
        as_of_utc: datetime,
        oi_to_mcap_history: Sequence[Decimal] = (),
        funding_history: Sequence[float] = (),
        perp_price: Decimal | None = None,
        spot_price: Decimal | None = None,
        spot_volume_usdt: Decimal | None = None,
        perp_volume_usdt: Decimal | None = None,
        coinbase_usd_price: Decimal | None = None,
        offshore_usdt_price: Decimal | None = None,
        etf_daily_flows_usdt: Sequence[TimestampedMetricPoint] = (),
        stablecoin_supply_usdt: Sequence[TimestampedMetricPoint] = (),
        btc_dominance_roc_pct: Decimal | None = None,
        alts_above_ema20_pct: Decimal | None = None,
    ) -> CryptoFlowSnapshot:
        """Produce a causal CryptoFlowSnapshot with graceful degradation on stale/missing feeds."""
        utc_now = _ensure_utc(as_of_utc, "as_of_utc")

        oi_ratio = oi_to_mcap_history[-1] if oi_to_mcap_history else None
        oi_z = compute_zscore(
            [float(x) for x in oi_to_mcap_history],
            self._config.min_oi_mcap_samples,
        )
        funding_streak = compute_funding_persistence(
            funding_history,
            self._config.persistent_funding_threshold,
        )
        basis_pct = compute_spot_perp_basis_pct(perp_price, spot_price)
        spot_perp_ratio = compute_spot_to_perp_volume_ratio(spot_volume_usdt, perp_volume_usdt)
        cb_premium = compute_coinbase_premium_pct(coinbase_usd_price, offshore_usdt_price)

        stale_feeds: list[str] = []
        etf_5d: Decimal | None = None
        if etf_daily_flows_usdt:
            visible_etf, etf_stale = select_point_in_time_series(
                etf_daily_flows_usdt,
                as_of_utc=utc_now,
                ttl_seconds=self._config.etf_flow_ttl_seconds,
            )
            if etf_stale:
                stale_feeds.append("etf_flows")
            elif visible_etf:
                etf_5d = sum((pt.value for pt in visible_etf[-5:]), Decimal(0))

        stable_growth: Decimal | None = None
        if stablecoin_supply_usdt:
            visible_st, st_stale = select_point_in_time_series(
                stablecoin_supply_usdt,
                as_of_utc=utc_now,
                ttl_seconds=self._config.stablecoin_ttl_seconds,
            )
            if st_stale:
                stale_feeds.append("stablecoin_supply")
            elif len(visible_st) >= 2 and visible_st[0].value > Decimal(0):
                base_val = visible_st[max(0, len(visible_st) - 7)].value
                if base_val > Decimal(0):
                    stable_growth = (visible_st[-1].value - base_val) / base_val

        high_oi_z = oi_z is not None and oi_z >= self._config.oi_crowding_z_threshold
        persistent_funding = funding_streak >= self._config.persistent_funding_min_bars
        levered_basis = (
            basis_pct is not None
            and basis_pct >= self._config.high_basis_pct_threshold
            and spot_perp_ratio is not None
            and spot_perp_ratio < self._config.min_spot_to_perp_ratio
        )
        leverage_crowded = high_oi_z or persistent_funding or levered_basis

        etf_outflow = etf_5d is not None and etf_5d < Decimal(0)
        stable_contracting = stable_growth is not None and stable_growth < Decimal(0)
        institutional_headwind = (etf_outflow or stable_contracting) and leverage_crowded

        altcoin_drain = (
            btc_dominance_roc_pct is not None
            and btc_dominance_roc_pct >= self._config.btc_dom_drain_roc_pct
            and alts_above_ema20_pct is not None
            and alts_above_ema20_pct <= self._config.min_alt_breadth_above_ema20
        )

        risk_mult = Decimal(1)
        notes: list[str] = []
        if institutional_headwind:
            risk_mult = min(risk_mult, Decimal("0.5"))
            notes.append("institutional headwind + crowded leverage")
        elif leverage_crowded:
            risk_mult = min(risk_mult, Decimal("0.75"))
            notes.append("crowded leverage")
        if altcoin_drain:
            notes.append("BTC.D drain active (altcoin longs paused)")
        if stale_feeds:
            risk_mult = min(risk_mult, self._config.stale_feed_risk_multiplier)
            notes.append(f"stale feeds: {','.join(stale_feeds)}")

        return CryptoFlowSnapshot(
            as_of_utc=utc_now,
            oi_to_mcap_ratio=oi_ratio,
            oi_to_mcap_zscore=oi_z,
            funding_persistence_count=funding_streak,
            spot_perp_basis_pct=basis_pct,
            spot_to_perp_volume_ratio=spot_perp_ratio,
            coinbase_premium_pct=cb_premium,
            etf_cumulative_5d_usdt=etf_5d,
            stablecoin_growth_pct=stable_growth,
            btc_dominance_roc_pct=btc_dominance_roc_pct,
            alts_above_ema20_pct=alts_above_ema20_pct,
            leverage_crowded=leverage_crowded,
            institutional_headwind=institutional_headwind,
            altcoin_drain_active=altcoin_drain,
            allow_altcoin_longs=not altcoin_drain,
            recommend_tighter_exits=leverage_crowded or institutional_headwind,
            flow_risk_multiplier=risk_mult,
            stale_feeds=tuple(stale_feeds),
            reason="normal flows" if not notes else "; ".join(notes),
        )