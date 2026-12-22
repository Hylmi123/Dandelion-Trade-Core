import math
from datetime import UTC, datetime
from decimal import Decimal

from src.fees import build_default_fee_registry
from src.scanner import (
    CandidateMarketInput,
    MultiCoinUniverseScanner,
    UniverseScannerConfig,
    compute_pairwise_correlation,
)

_NOW = datetime(2026, 12, 22, 14, 30, 0, tzinfo=UTC)


def _cand(
    symbol: str,
    *,
    vol: Decimal = Decimal(100_000_000),
    spread: Decimal = Decimal("0.0002"),
    liq: Decimal = Decimal(500_000),
    atr_pct: Decimal = Decimal("0.015"),
    tsmom: Decimal = Decimal("0.05"),
    returns: tuple[float, ...] = (),
    is_linear_swap: bool = True,
) -> CandidateMarketInput:
    return CandidateMarketInput(
        symbol=symbol,
        is_linear_swap=is_linear_swap,
        quote_volume_24h_usdt=vol,
        spread_pct=spread,
        in_band_bid_liquidity_usdt=liq,
        in_band_ask_liquidity_usdt=liq,
        atr_pct=atr_pct,
        tsmom_return=tsmom,
        returns_history=returns,
    )


def test_pairwise_correlation_helper() -> None:
    base = [math.sin(i * 0.4) * 0.02 for i in range(25)]
    ortho = [math.cos(i * 1.3 + 0.5) * 0.02 for i in range(25)]
    corr_same = compute_pairwise_correlation(base, [v * 1.2 for v in base])
    corr_ortho = compute_pairwise_correlation(base, ortho)
    assert corr_same is not None and corr_same > 0.99
    assert corr_ortho is not None and abs(corr_ortho) < 0.5
    assert compute_pairwise_correlation([0.01] * 10, [0.02] * 10) is None


def test_scanner_filters_fees_volume_spread_and_enforces_correlation_diversity() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")
    base_wave = tuple(math.sin(i * 0.35) * 0.02 for i in range(25))
    clone_wave = tuple(v * 1.15 for v in base_wave)
    indep_wave = tuple(math.cos(i * 1.1 + 0.3) * 0.02 for i in range(25))

    candidates = [
        _cand("BTC/USDT:USDT", tsmom=Decimal("0.12"), returns=base_wave),
        _cand("BTC_CLONE/USDT:USDT", tsmom=Decimal("0.10"), returns=clone_wave),
        _cand("SOL/USDT:USDT", tsmom=Decimal("0.08"), returns=indep_wave),
        _cand("ILLIQUID/USDT:USDT", liq=Decimal(5_000)),
        _cand("LOWVOL/USDT:USDT", vol=Decimal(1_000_000)),
        _cand("WIDESPREAD/USDT:USDT", spread=Decimal("0.005")),
        _cand("LOWATR/USDT:USDT", atr_pct=Decimal("0.0005")),  # fails cost-to-ATR gate
        _cand("SPOT/USDT", is_linear_swap=False),
    ]
    scanner = MultiCoinUniverseScanner(
        UniverseScannerConfig(max_pairwise_correlation=0.85, max_selected_symbols=3)
    )
    res = scanner.scan(candidates, fee_profile=binance, as_of_utc=_NOW)

    assert res.selected_symbols == ("BTC/USDT:USDT", "SOL/USDT:USDT")
    by_sym = {d.symbol: d for d in res.decisions}
    assert by_sym["BTC_CLONE/USDT:USDT"].passed_hard_filters is True
    assert by_sym["BTC_CLONE/USDT:USDT"].selected is False
    assert "Correlation" in (by_sym["BTC_CLONE/USDT:USDT"].rejection_reason or "")
    assert by_sym["ILLIQUID/USDT:USDT"].passed_hard_filters is False
    assert by_sym["LOWATR/USDT:USDT"].passed_hard_filters is False
    assert by_sym["SPOT/USDT"].passed_hard_filters is False


def test_scanner_pauses_altcoins_when_btc_drain_active() -> None:
    binance = build_default_fee_registry().get_profile("binanceusdm")
    candidates = [
        _cand("BTC/USDT:USDT"),
        _cand("ETH/USDT:USDT"),
        _cand("DOGE/USDT:USDT"),
    ]
    res = MultiCoinUniverseScanner().scan(
        candidates,
        fee_profile=binance,
        as_of_utc=_NOW,
        allow_altcoin_entries=False,
    )
    assert set(res.selected_symbols) == {"BTC/USDT:USDT", "ETH/USDT:USDT"}
    doge = next(d for d in res.decisions if d.symbol == "DOGE/USDT:USDT")
    assert doge.selected is False
    assert "Altcoin" in (doge.rejection_reason or "")