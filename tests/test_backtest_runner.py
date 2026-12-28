import json
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from src.adapters.ccxt_futures import InstrumentMetadata
from src.backtest.baseline_runner import run_baseline_backtest, run_default_baseline_wfo
from src.backtest.data_loader import (
    load_backtest_bars_from_csv,
    load_backtest_bars_from_json,
    save_wfo_report_json,
)
from src.backtest.models import BacktestBar, BacktestConfig
from src.backtest.walk_forward import WFOConfig
from src.fees import ExecutionRole, build_default_fee_registry
from src.models.schemas import Candle

_T0 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)


def _meta() -> InstrumentMetadata:
    return InstrumentMetadata(
        symbol="BTC/USDT:USDT",
        base="BTC",
        quote="USDT",
        settle="USDT",
        contract_size=Decimal(1),
        quantity_step=Decimal("0.001"),
        price_tick=Decimal("0.1"),
        min_amount=Decimal("0.001"),
        min_notional_usdt=Decimal(5),
    )


def _trending_bars(count: int) -> list[BacktestBar]:
    bars: list[BacktestBar] = []
    price = 50_000.0
    for i in range(count):
        ts = _T0 + timedelta(hours=i)
        drift = 140.0 if (i % 45) < 35 else -90.0
        noise = math.sin(i * 0.9) * 30.0
        close_p = price + drift + noise
        high_p = max(price, close_p) + 80.0
        low_p = min(price, close_p) - 80.0
        bars.append(
            BacktestBar(
                candle=Candle(
                    symbol="BTC/USDT:USDT",
                    timeframe="1h",
                    timestamp=ts,
                    open=price,
                    high=high_p,
                    low=low_p,
                    close=close_p,
                    volume=200.0,
                ),
                mark_price=Decimal(str(round(close_p, 2))),
                funding_rate=Decimal("0.0001"),
            )
        )
        price = close_p
    return bars


def test_csv_and_json_loaders_deduplicate_sort_and_validate(tmp_path: Path) -> None:
    csv_file = tmp_path / "bars.csv"
    csv_file.write_text(
        "timestamp,open,high,low,close,volume,funding_rate,macro_event_active\n"
        "2026-06-01T02:00:00Z,102,106,101,105,20,0.0002,true\n"
        "2026-06-01T01:00:00Z,100,104,99,102,10,0.0001,0\n"
        "2026-06-01T01:00:00Z,100,105,99,103,15,0.0001,0\n",
        encoding="utf-8",
    )
    loaded_csv = load_backtest_bars_from_csv(csv_file, symbol="BTC/USDT:USDT", timeframe="1h")
    assert len(loaded_csv) == 2
    assert loaded_csv[0].candle.close == pytest.approx(103.0)
    assert loaded_csv[0].mark_price == Decimal(103)
    assert loaded_csv[1].macro_event_active is True

    json_file = tmp_path / "bars.json"
    ts_ms = int(_T0.timestamp() * 1000)
    json_file.write_text(
        json.dumps(
            [
                {
                    "timestamp": ts_ms,
                    "open": "50000",
                    "high": "50200",
                    "low": "49900",
                    "close": "50100",
                    "volume": "50",
                    "mark_price": "50105",
                }
            ]
        ),
        encoding="utf-8",
    )
    loaded_json = load_backtest_bars_from_json(json_file, symbol="BTC/USDT:USDT")
    assert len(loaded_json) == 1
    assert loaded_json[0].mark_price == Decimal(50_105)

    bad_json = tmp_path / "bad.json"
    bad_json.write_text('{"not": "a list"}', encoding="utf-8")
    with pytest.raises(TypeError, match="list"):
        load_backtest_bars_from_json(bad_json, symbol="BTC/USDT:USDT")

    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("timestamp,open\n2026-06-01T00:00:00Z,100\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing required"):
        load_backtest_bars_from_csv(bad_csv, symbol="BTC/USDT:USDT")


def test_baseline_runner_and_default_wfo_report_export(tmp_path: Path) -> None:
    bars = _trending_bars(120)
    meta = _meta()
    binance = build_default_fee_registry().get_profile("binanceusdm")
    bt_cfg = BacktestConfig(
        initial_equity_usdt=Decimal(10_000),
        fee_profile=binance,
        entry_role=ExecutionRole.TAKER,
        exit_role=ExecutionRole.MAKER,
        touch_through_ticks=1,
    )

    out_adaptive = run_baseline_backtest(
        bars,
        {
            "ker_period": 6,
            "tsmom_period": 6,
            "atr_period": 5,
            "vol_lookback": 15,
            "structure_half_window": 4,
            "trend_enter_ker": 0.30,
            "use_adaptive_exit": True,
        },
        bt_cfg,
        meta,
    )
    assert out_adaptive.bars_processed == 120
    assert len(out_adaptive.bar_returns) == 120
    assert len(out_adaptive.trades) >= 1

    out_fixed = run_baseline_backtest(
        bars,
        {
            "ker_period": 6,
            "tsmom_period": 6,
            "atr_period": 5,
            "vol_lookback": 15,
            "structure_half_window": 4,
            "trend_enter_ker": 0.30,
            "use_adaptive_exit": False,
        },
        bt_cfg.model_copy(update={"entry_role": ExecutionRole.MAKER}),
        meta,
    )
    assert out_fixed.bars_processed == 120

    wfo_cfg = WFOConfig(
        initial_train_bars=60,
        purge_gap_bars=4,
        test_bars=25,
        sealed_holdout_bars=15,
        min_train_trades=0,
    )
    result = run_default_baseline_wfo(
        bars,
        metadata=meta,
        fee_profile=binance,
        wfo_config=wfo_cfg,
        bt_config=bt_cfg,
        parameter_grid=[
            {
                "ker_period": 6,
                "tsmom_period": 6,
                "atr_period": 5,
                "vol_lookback": 15,
                "structure_half_window": 4,
                "trend_enter_ker": 0.30,
            }
        ],
    )
    assert result.total_slices == 1
    assert len(result.cost_stress_ladder) == 4

    report_path = save_wfo_report_json(result, tmp_path / "reports" / "wfo.json")
    assert report_path.exists()
    parsed = json.loads(report_path.read_text(encoding="utf-8"))
    assert parsed["symbol"] == "BTC/USDT:USDT"