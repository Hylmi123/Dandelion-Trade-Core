import math
import secrets
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.backtest.models import BacktestBar
from src.execution.circuit_breaker import CircuitBreaker
from src.fees import build_default_fee_registry
from src.models.schemas import Candle
from src.security import CredentialVault, LocalEnvKeyProvider
from src.storage import DecisionLogRecord, SQLiteAuditStorage, StorageAuditSinkAdapter
from src.storage.migrations import (
    load_historical_bars_v2,
    migrate_sqlite_v1_to_v2,
    save_historical_bars_v2,
)
from src.web import LocalSessionGuard, create_local_web_app
from src.web.backtest_views import compute_smart_venue_hint

_NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


def _sample_csv(count: int) -> str:
    lines = ["timestamp,open,high,low,close,volume,funding_rate"]
    price = 50_000.0
    for i in range(count):
        ts = (_NOW - timedelta(hours=count - i)).isoformat().replace("+00:00", "Z")
        drift = 120.0 if (i % 40) < 30 else -80.0
        close_p = price + drift + math.sin(i * 0.8) * 20.0
        high_p = max(price, close_p) + 70.0
        low_p = min(price, close_p) - 70.0
        lines.append(f"{ts},{price:.2f},{high_p:.2f},{low_p:.2f},{close_p:.2f},150,0.0001")
        price = close_p
    return "\n".join(lines)


def test_sqlite_v1_to_v2_migration_backup_idempotency_and_bars(tmp_path: Path) -> None:
    from uuid import uuid4

    db_file = tmp_path / "dandelion.db"
    bak_dir = tmp_path / "backups"

    with SQLiteAuditStorage(db_file) as store:
        store.append_decision(
            DecisionLogRecord(
                decision_id=uuid4(),
                timestamp=_NOW,
                market_type="cex_perpetual_futures",
                symbol="BTC/USDT:USDT",
                regime="trend_pullback",
                action="BUY",
                total_score=Decimal(85),
                activation_threshold=Decimal(75),
                breakdown_json="[]",
            )
        )

    mig_1 = migrate_sqlite_v1_to_v2(db_file, backup_dir=bak_dir)
    assert mig_1.from_version == 1
    assert mig_1.to_version == 2
    assert mig_1.already_current is False
    assert mig_1.backup_path is not None and mig_1.backup_path.exists()

    mig_2 = migrate_sqlite_v1_to_v2(db_file, backup_dir=bak_dir)
    assert mig_2.already_current is True
    assert mig_2.backup_path is None

    with SQLiteAuditStorage(db_file) as store:
        assert store.count_summary()["decisions"] == 1

    bars = [
        BacktestBar(
            candle=Candle(
                symbol="BTC/USDT:USDT",
                timeframe="1h",
                timestamp=_NOW,
                open=50000.0,
                high=50200.0,
                low=49900.0,
                close=50100.0,
                volume=100.0,
            ),
            mark_price=Decimal("50102.123456"),
            funding_rate=Decimal("0.000125"),
        )
    ]
    assert save_historical_bars_v2(db_file, bars) == 1
    loaded = load_historical_bars_v2(db_file, symbol="BTC/USDT:USDT", timeframe="1h")
    assert len(loaded) == 1
    assert loaded[0].mark_price == Decimal("50102.123456")
    assert loaded[0].funding_rate == Decimal("0.000125")


def test_smart_venue_hint_and_backtest_web_ui_and_launchers(tmp_path: Path) -> None:
    registry = build_default_fee_registry()
    hint = compute_smart_venue_hint(
        registry,
        funding_rates_by_venue={
            "binanceusdm": Decimal("0.0005"),
            "bitget": Decimal("0.0005"),
            "bybit": Decimal("0.0005"),
            "gate": Decimal("0.0005"),
            "kucoinfutures": Decimal("0.0005"),
            "okx": Decimal("0.0001"),
        },
    )
    assert hint.exchange_id == "okx"
    assert hint.effective_cost_bps == Decimal("5.0000")
    assert hint.exchange_id != "hyperliquid"

    store = SQLiteAuditStorage(tmp_path / "ui.db")
    kms = LocalEnvKeyProvider({"k1": secrets.token_bytes(32)}, active_key_version="k1")
    vault = CredentialVault(kms, audit_sink=StorageAuditSinkAdapter(store), clock=lambda: _NOW)
    guard = LocalSessionGuard()
    app = create_local_web_app(
        vault=vault,
        circuit_breaker=CircuitBreaker(clock=lambda: _NOW),
        storage=store,
        session_guard=guard,
        fee_registry=registry,
        clock=lambda: _NOW,
    )
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    try:
        assert client.get("/backtest").status_code == 401
        client.post("/session/unlock", data={"session_token": guard.session_token})
        assert client.get("/backtest").status_code == 200

        bad_csrf = client.post("/backtest/run", data={"csrf_token": "wrong"})
        assert bad_csrf.status_code == 403

        bad_csv = client.post(
            "/backtest/run",
            data={"csrf_token": guard.csrf_token, "csv_text": "bad,csv\n1,2\n"},
        )
        assert bad_csv.status_code == 400

        ok_res = client.post(
            "/backtest/run",
            data={
                "csrf_token": guard.csrf_token,
                "symbol": "BTC/USDT:USDT",
                "exchange_id": "binanceusdm",
                "initial_train_bars": "60",
                "purge_gap_bars": "4",
                "test_bars": "25",
                "sealed_holdout_bars": "15",
                "csv_text": _sample_csv(115),
            },
        )
        assert ok_res.status_code == 200
        assert "OPTIMISTIC" in ok_res.text
        assert "STANDARD" in ok_res.text
        assert "Smart Venue Hint" in ok_res.text
    finally:
        store.close()

    assert "src.web.launcher" in Path("Start-Dandelion.bat").read_text(encoding="utf-8")
    assert "src.web.launcher" in Path("Start-Dandelion.command").read_text(encoding="utf-8")